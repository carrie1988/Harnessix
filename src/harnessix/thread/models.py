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

import hashlib
import json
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


# 一个Turn的资源预算，随TurnStarted持久化，此后（包括重启续跑）不再改变。
# max_steps限制模型步骤数；max_tokens限制已记账的输入加输出Token，达到后不再开始新的模型步骤或尝试；
# timeout_seconds是从Turn创建起算的墙钟时限，暂停与重启都不重置（见approvals.remaining_seconds）；
# max_output_chars限制单个模型步骤的输出字符数与单个工具结果的大小；max_tool_calls_per_step限制
# 一次模型响应里的工具调用数。
class Budget(ContractModel):
    max_steps: int = Field(default=16, ge=1, le=1000)
    max_tokens: int = Field(default=100_000, ge=1)
    timeout_seconds: float = Field(default=120.0, gt=0, le=86400, allow_inf_nan=False)
    max_output_chars: int = Field(default=65536, ge=1, le=1_000_000)
    max_tool_calls_per_step: int = Field(default=32, ge=1, le=128)


# 已记账的Token用量，输入与输出分开累加。Turn.usage是整个Turn的累计（含Compaction摘要请求）；
# UsageRecorded里是一个模型步骤的响应所报告的用量。
class Usage(ContractModel):
    input_tokens: int = Field(default=0, ge=0)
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
    ACCEPTED = "accepted"
    PREPARING_CONTEXT = "preparing_context"
    CALLING_MODEL = "calling_model"
    EXECUTING_TOOLS = "executing_tools"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_ACTION = "waiting_action"
    WAITING_INPUT = "waiting_input"
    FINALIZING = "finalizing"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


# TurnStatus在Agent Event v18时的冻结副本（没有WAITING_INPUT），供已发布的冒烟报告合同
# `smoke.contracts.SmokeReport`使用。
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


# 保持历史JSON Schema的定义名；Python符号名明确标识冻结边界。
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
    STARTED = "started"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


# 文本Item：用户消息、助手回复或推理摘要。user_message可以是Turn的首个输入，也可以是运行中追加的
# Steering输入（v19起）；其余两种只能在模型步骤内产生。文本在Item完成时可以与开始时不同。
class TextContent(ContractModel):
    kind: Literal["user_message", "assistant_message", "reasoning_summary"]
    text: str = Field(default="", max_length=1_000_000)


# 模型发起的一次工具调用，连同调用时的工具契约（版本、副作用等级、是否需要审批、契约指纹）一起
# 持久化；执行前宿主按tool_fingerprint核对工具定义未变（tools.runtime）。
# call_id由宿主生成，在Thread的模型历史内唯一，回放给模型的调用ID也由它导出（models._history）；
# provider_call_id是模型服务原始给出的ID，只作记录。
class ToolCallContent(ContractModel):
    kind: Literal["tool_call"] = "tool_call"
    call_id: UUID
    provider_call_id: str = Field(min_length=1, max_length=256)
    tool: str = Field(min_length=1, max_length=256)
    tool_version: str = Field(min_length=1, max_length=128)
    effect_class: EffectClass
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    requires_approval: bool = False
    tool_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ToolCallRejectionContent(ContractModel):
    """已完成的目录拒绝事实，不携带可执行工具契约或原参数。"""

    kind: Literal["tool_call_rejection"] = "tool_call_rejection"
    call_id: UUID
    provider_call_id: str = Field(min_length=1, max_length=256, strict=True)
    model_step: int = Field(ge=1, le=1000, strict=True)
    reason: Literal["unregistered_tool", "invalid_arguments_json"] = "unregistered_tool"


# ask_user工具的参数：一个问题与至多8个可选答案。
class AskUserInput(ContractModel):
    question: str = Field(min_length=1, max_length=4000)
    options: tuple[str, ...] = Field(default_factory=tuple, max_length=8)

    @field_validator("options")
    @classmethod
    def valid_options(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """选项必须互不相同、非空且不超过500字符；QuestionRequestContent复用这条规则。"""
        if len(set(value)) != len(value) or any(
            not option or len(option) > 500 for option in value
        ):
            raise ValueError("提问选项必须唯一且长度有效")
        return value


# ask_user调用在Turn里落下的持久提问（v19起），只能在EXECUTING_TOOLS为当前未结算的ask_user调用
# 生成，每个调用至多一个。提问完成后Turn才能进入WAITING_INPUT。
class QuestionRequestContent(ContractModel):
    kind: Literal["question_request"] = "question_request"
    question_id: UUID
    call_id: UUID
    question: str = Field(min_length=1, max_length=4000)
    options: tuple[str, ...] = Field(default_factory=tuple, max_length=8)

    @field_validator("options")
    @classmethod
    def valid_options(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """与`AskUserInput.valid_options`相同的选项规则。"""
        return AskUserInput.valid_options(value)


# 用户对一条持久提问的回答（v19起），只能在WAITING_INPUT提交，每个question_id只答一次；
# 有了唯一回答，Turn才能回到EXECUTING_TOOLS去结算该ask_user调用。
class QuestionAnswerContent(ContractModel):
    kind: Literal["question_answer"] = "question_answer"
    question_id: UUID
    call_id: UUID
    answer: str = Field(min_length=1, max_length=4000)


class PatchEffect(ContractModel):
    """Session 私有的有界效果事实；模型不可注入，不是执行许可。"""

    workspace_id: UUID
    plan_id: UUID
    request_id: Revision
    approval_fingerprint: Revision
    state: PatchState
    origin: Literal["execution", "recovery"]


class PatchBatchEffect(ContractModel):
    """有界组效果证据；完整批准留在审批 Item，不回灌模型。"""

    workspace_id: UUID
    batch_id: UUID
    request_id: Revision
    approval_fingerprint: Revision
    origin: Literal["execution", "recovery"]
    execution: BatchExecutionResult | None = None

    @model_validator(mode="after")
    def bound_execution(self) -> Self:
        """附带的运行必须已结束且属于本组；整个效果序列化后不超过8192字节。"""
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
PROCESS_RESOLVED_STATUSES = frozenset(
    {
        ActionStatus.DENIED,
        ActionStatus.SUCCEEDED,
        ActionStatus.FAILED,
        ActionStatus.UNKNOWN,
        ActionStatus.MANUAL_INTERVENTION,
    }
)


class ProcessActionEffect(ContractModel):
    """Session私有Action投影；不包含argv、输出或执行许可。"""

    plan_fingerprint: Revision
    action_id: UUID
    action_fingerprint: Revision
    status: ActionStatus
    result_fingerprint: Revision | None = None
    origin: Literal["execution", "recovery"]

    @model_validator(mode="after")
    def resolved_result(self) -> Self:
        """状态必须可投影（等待中或已有结论）；已有结论时必须带Action Result指纹。"""
        if self.status not in PROCESS_WAITING_STATUSES | PROCESS_RESOLVED_STATUSES:
            raise ValueError("Process Action状态不可投影到等待边界")
        if self.status in PROCESS_RESOLVED_STATUSES and self.result_fingerprint is None:
            raise ValueError("Process终止投影缺少Action Result指纹")
        return self


# 历史合同：一次Process Action状态观察（v9起），只出现在旧Session里。只能在WAITING_ACTION、
# Action审批已有决定之后按调用追加；每条观察必须能沿ALLOWED_ACTION_TRANSITIONS从上一条到达，
# 已有结论之后不再追加（见reducer_support._validate_process_state）。
class ProcessActionStateContent(ContractModel):
    kind: Literal["process_action_state"] = "process_action_state"
    call_id: UUID
    effect: ProcessActionEffect


# 一次工具调用的结果；每个调用恰好一个，结果完成后调用才算结算。outcome=unknown表示副作用可能已提交
# 但结论不确定：所在Turn不能以COMPLETED或CANCELLED结束，也不能被重试。
# patch、patch_batch、process、trusted_action是宿主写入的私有效果证据（不是模型输出），至多出现
# 一个；现行产品只写trusted_action，其余三种只出现在旧Session里。diff_artifact只能随patch_batch或
# trusted_action出现。
class ToolResultContent(ContractModel):
    kind: Literal["tool_result"] = "tool_result"
    call_id: UUID
    outcome: Literal["succeeded", "failed", "cancelled", "unknown"]
    output: JsonValue = None
    error: AgentFailure | None = None
    action_id: UUID | None = None
    patch: PatchEffect | None = None
    patch_batch: PatchBatchEffect | None = None
    process: ProcessActionEffect | None = None
    trusted_action: TrustedActionEffect | None = None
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
    kind: Literal["approval_request"] = "approval_request"
    approval_id: UUID
    call_id: UUID
    request_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    decision: ApprovalRecord | None = None
    policy_version: Literal["kernel-read-only/v1"] = "kernel-read-only/v1"


# 历史合同：受管副本单文件Patch（apply_patch）的审批请求（v6起），只为读取与重放旧Session保留；
# 现行Runtime拒绝恢复执行它（agent.runtime_configuration.ensure_approval_runtime）。
class PatchApprovalRequestContent(ContractModel):
    kind: Literal["patch_approval_request"] = "patch_approval_request"
    policy_version: Literal["kernel-managed-patch/v1"] = "kernel-managed-patch/v1"
    approval_id: UUID
    call_id: UUID
    plan: ManagedPatchCallPlan
    request_fingerprint: Revision
    decision: ApprovalRecord | None = None

    @model_validator(mode="after")
    def bound_plan(self) -> Self:
        """请求与计划必须属于同一调用，且请求指纹等于计划的审批指纹。"""
        if (
            self.call_id != self.plan.call_id
            or self.request_fingerprint != self.plan.approval_fingerprint
        ):
            raise ValueError("写审批必须绑定完整调用计划")
        return self


# 历史合同：受管副本整组Patch（apply_patch_batch）的审批请求（v7起；diff_artifact v8起），只为读取
# 与重放旧Session保留；现行Runtime拒绝恢复执行它。
class PatchBatchApprovalRequestContent(ContractModel):
    kind: Literal["patch_batch_approval_request"] = "patch_batch_approval_request"
    policy_version: Literal["kernel-managed-patch-batch/v1"] = "kernel-managed-patch-batch/v1"
    approval_id: UUID
    call_id: UUID
    plan: ManagedPatchBatchCallPlan
    request_fingerprint: Revision
    decision: ApprovalRecord | None = None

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
        """请求与计划必须属于同一调用，且请求指纹等于计划的审批指纹。"""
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
    kind: Literal["process_approval_request"] = "process_approval_request"
    policy_version: Literal["kernel-process-action/v1"] = "kernel-process-action/v1"
    approval_id: UUID
    call_id: UUID
    plan: AgentProcessCallPlan
    request_fingerprint: Revision
    action_status: ActionStatus = ActionStatus.PENDING_APPROVAL
    decision: ApprovalRecord | None = None

    @model_validator(mode="after")
    def bound_action(self) -> Self:
        """请求须绑定同一调用的完整Action计划，且决定与action_status一致。

        未决定时只能是PENDING_APPROVAL；拒绝时只能是DENIED；批准时是等待中或除DENIED外的结论状态。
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
    step_id: str = Field(min_length=1, max_length=128)
    description: str = Field(min_length=1, max_length=2000)
    status: Literal["pending", "in_progress", "completed"] = "pending"


# 模型自报的任务计划（v3起），由内置规划控制（agent.planning）在PREPARING_CONTEXT写入。每份新计划
# 用supersedes指向Thread内最新一份已完成的计划，首份为空，形成一条线性链。
class PlanContent(ContractModel):
    kind: Literal["plan"] = "plan"
    steps: tuple[PlanStep, ...] = Field(min_length=1, max_length=32)
    supersedes: UUID | None = None

    @model_validator(mode="after")
    def unique_steps(self) -> Self:
        """步骤ID必须唯一，且至多一步处于in_progress。"""
        if len({step.step_id for step in self.steps}) != len(self.steps):
            raise ValueError("Plan 步骤 ID 必须唯一")
        if sum(step.status == "in_progress" for step in self.steps) > 1:
            raise ValueError("Plan 最多有一个进行中步骤")
        return self


# 早期的Compaction摘要Item（v3起）：用一段摘要代替已终结Turn里若干完成的消息与工具Item，且不能
# 拆散调用与结果（见item_reducer）。现行Compaction改用账本事件
# （context.compaction_ledger_contracts）与活动窗口CompactionWindow，产品不再写这种Item。
class CompactionContent(ContractModel):
    kind: Literal["context_compaction"] = "context_compaction"
    source_item_ids: tuple[UUID, ...] = Field(min_length=1, max_length=4096)
    summary: str = Field(min_length=1, max_length=1_000_000)
    tokens_before: int = Field(ge=1)
    tokens_after: int = Field(ge=0)
    tokenizer: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_compression(self) -> Self:
        """来源Item不可重复，且摘要后的Token数必须少于摘要前。"""
        if len(set(self.source_item_ids)) != len(self.source_item_ids):
            raise ValueError("Compaction 来源 Item 不可重复")
        if self.tokens_after >= self.tokens_before:
            raise ValueError("Compaction 记录必须减少报告的 Token 数量")
        return self


# Turn的终止错误事实（v3起）。v3起的事件里，非成功终态之前必须先完成一条Error Item，且最后一条的
# failure等于终态事件携带的错误；存在已完成Error Item的Turn不能以COMPLETED结束。
class ErrorContent(ContractModel):
    kind: Literal["error"] = "error"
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
    item_id: UUID
    status: ItemStatus
    content: ItemContent
    error: AgentFailure | None = None


# Fork快照里一个Artifact的历史所有者。子Thread的模型历史引用继承来的Artifact时，按这里记录的Thread
# 核对Artifact归属（context.tool_result_view、artifacts.batch_verify），而不是当作子Thread自己的。
class ForkArtifactOwner(ContractModel):
    artifact_id: UUID
    owner_thread_id: UUID


class _ThreadForkSnapshotBase(ContractModel):
    """Fork继承的只读历史；不属于子Thread的可执行Turn。"""

    _allow_rejections: ClassVar[bool] = False
    authority: Literal["none"] = "none"
    request_id: str = Field(min_length=1, max_length=256)
    source_thread_id: UUID
    source_sequence: int = Field(ge=1, strict=True)
    through_turn_id: UUID | None = None
    source_compaction_window_id: UUID | None = None
    source_thread_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    view_history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    tool_result_view_policy: ToolResultViewPolicy
    items: tuple[Item, ...] = Field(default_factory=tuple, max_length=8192)
    tool_result_view_decisions: tuple[ToolResultViewDecision, ...] = Field(
        default_factory=tuple, max_length=8192
    )
    artifact_owners: tuple[ForkArtifactOwner, ...] = Field(default_factory=tuple, max_length=16384)

    @model_validator(mode="after")
    def safe_history(self) -> Self:
        """继承历史必须闭合、可复现，否则校验失败。

        具体为：只含已完成的文本、调用与结果Item（v2另允许目录拒绝及其固定结果），每个调用恰好有
        一个后续结果；每个Tool Result恰好冻结一个模型视图决定；Artifact所有者与视图引用一一对应；
        规范JSON不超过8 MiB，且摘要等于source_history_sha256。
        """
        if len({item.item_id for item in self.items}) != len(self.items):
            raise ValueError("Fork历史Item身份重复")
        calls: set[UUID] = set()
        settled: set[UUID] = set()
        result_ids: set[UUID] = set()
        for item in self.items:
            history_types = (
                (TextContent, ToolCallContent, ToolResultContent, ToolCallRejectionContent)
                if self._allow_rejections
                else (TextContent, ToolCallContent, ToolResultContent)
            )
            if item.status != ItemStatus.COMPLETED or not isinstance(item.content, history_types):
                raise ValueError("Fork只能继承已完成的模型历史Item")
            if isinstance(item.content, ToolCallContent | ToolCallRejectionContent):
                if item.content.call_id in calls:
                    raise ValueError("Fork历史Tool Call身份重复")
                calls.add(item.content.call_id)
            elif isinstance(item.content, ToolResultContent):
                if item.content.call_id not in calls or item.content.call_id in settled:
                    raise ValueError("Fork历史Tool Result缺少唯一前置调用")
                settled.add(item.content.call_id)
                result_ids.add(item.item_id)
        if calls != settled:
            raise ValueError("Fork历史不能继承未结算Tool Call")
        if self._allow_rejections:
            from harnessix.domain.errors import KernelError
            from harnessix.thread.tool_rejections import require_closed_rejection_items

            try:
                require_closed_rejection_items(self.items)
            except KernelError:
                raise ValueError("Fork工具拒绝事实及结果不完整或无效") from None
        decisions = self.tool_result_view_decisions
        if (
            len({decision.item_id for decision in decisions}) != len(decisions)
            or {decision.item_id for decision in decisions} != result_ids
        ):
            raise ValueError("Fork历史必须为每个Tool Result冻结唯一模型视图")
        owner_ids = [owner.artifact_id for owner in self.artifact_owners]
        referenced_ids = {
            binding.artifact.artifact_id
            for decision in decisions
            for binding in decision.references
        }
        if len(set(owner_ids)) != len(owner_ids) or set(owner_ids) != referenced_ids:
            raise ValueError("Fork历史Artifact所有者必须完整且唯一")
        encoded = json.dumps(
            [item.model_dump(mode="json") for item in self.items],
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        if len(encoded) > 8_388_608:
            raise ValueError("Fork历史超过8 MiB持久化上限")
        if hashlib.sha256(encoded).hexdigest() != self.source_history_sha256:
            raise ValueError("Fork历史摘要与Item不一致")
        return self


class ThreadForkSnapshot(_ThreadForkSnapshotBase):
    """冻结v1白名单；禁止在旧快照中加入拒绝历史。"""

    spec_version: Literal["harnessix.thread-fork/v1"] = "harnessix.thread-fork/v1"


class ThreadForkSnapshotV2(_ThreadForkSnapshotBase):
    """v2继承闭合拒绝历史；拒绝记录不携带执行权限。"""

    _allow_rejections: ClassVar[bool] = True
    spec_version: Literal["harnessix.thread-fork/v2"] = "harnessix.thread-fork/v2"


# 按spec_version区分的Fork快照。新Fork写v2；同一Fork请求已有子Thread时沿用它原来的版本。
ThreadForkSnapshotRecord = Annotated[
    ThreadForkSnapshot | ThreadForkSnapshotV2, Field(discriminator="spec_version")
]


# Thread的归档记录（v16起），由ThreadArchived归约产生；archived_event_sequence等于归档事件的序号。
# 归档后Thread不再接受事件，也不能作为Fork来源。
class ThreadArchiveRecord(ContractModel):
    spec_version: Literal["harnessix.thread-archive/v1"] = "harnessix.thread-archive/v1"
    archived_event_sequence: int = Field(ge=2, strict=True)
    archived_at: AwareDatetime
    reason: str | None = Field(default=None, min_length=1, max_length=1000)


# 一次Compaction摘要发布后的活动模型历史窗口（v15起）。此后的模型历史由history_item_ids（首条用户
# 消息、摘要与保留的Item）加上发布后新增的原始Item组成，而不再是完整原始历史。
# raw_history_*记录发布时原始历史的长度、末项与身份摘要：以后据此确认这段前缀没有变化，并找出新增
# 的原始Item。history_tokens按历史文档的UTF-8字节数计量。窗口由CompactionWindowActivated发布，
# 必须紧跟摘要的结束事件；Reducer按context.compaction_window.build_compaction_window重建并逐字比对。
class CompactionWindow(ContractModel):
    spec_version: Literal["harnessix.compaction-window/v1"] = "harnessix.compaction-window/v1"
    window_id: UUID
    compaction_id: UUID
    previous_window_id: UUID | None = None
    source_finished_event_sequence: int = Field(ge=3, strict=True)
    activated_event_sequence: int = Field(ge=4, strict=True)
    model_step: int = Field(ge=1, le=1000, strict=True)
    history_item_ids: tuple[UUID, ...] = Field(min_length=2, max_length=8192)
    history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    history_tokens: int = Field(ge=1, le=8_388_608, strict=True)
    raw_history_items: int = Field(ge=1, le=8_388_608, strict=True)
    raw_history_last_item_id: UUID
    raw_history_ids_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    activated_at: AwareDatetime

    @model_validator(mode="after")
    def coherent_window(self) -> Self:
        """发布事件必须紧邻摘要的结束事件，且窗口内的Item身份不重复。"""
        if self.activated_event_sequence != self.source_finished_event_sequence + 1:
            raise ValueError("窗口发布事件必须紧邻候选结束事件")
        if len(set(self.history_item_ids)) != len(self.history_item_ids):
            raise ValueError("活动窗口Item身份重复")
        return self


# 一个Turn的完整投影：用户的一次请求从接纳到终态的Item、模型尝试、Compaction账本与Context检查记录。
# request_id在Thread内唯一，request_fingerprint由接纳时的输入算出，同一请求重复提交时据此幂等接纳；
# retry_of_turn_id指向被重试的直接前一个Turn（v17起）。model_steps是已开始的模型步骤数，usage_step是
# 最后一个已记录完整响应用量的步骤：两者相等说明当前步骤的响应已经完整结束。
class Turn(ContractModel):
    turn_id: UUID
    request_id: str
    request_fingerprint: str
    retry_of_turn_id: UUID | None = None
    execution_mode: Literal["immediate", "deferred"] = "immediate"
    status: TurnStatus = TurnStatus.ACCEPTED
    budget: Budget
    trace_context: TraceContext | None = None
    items: tuple[Item, ...] = ()
    model_steps: int = 0
    usage_step: int = 0
    usage: Usage = Field(default_factory=Usage)
    model_attempts: tuple[ModelAttempt, ...] = ()
    compactions: tuple[CompactionRecord, ...] = Field(default_factory=tuple, max_length=1000)
    context_inspections: tuple[ContextInspectionRecord, ...] = ()
    tool_result_view_decisions: tuple[ToolResultViewDecision, ...] = ()
    model_history_inspections: tuple[ModelHistoryInspectionRecord, ...] = ()
    error: AgentFailure | None = None
    created_at: datetime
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

        条件：每个模型步骤都有尝试记录，全部尝试已结束且用量完整，没有开放的Compaction。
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
class Thread(ContractModel):
    thread_id: UUID
    workspace: str
    sequence: int = 0
    active_turn_id: UUID | None = None
    turns: tuple[Turn, ...] = ()
    compaction_windows: tuple[CompactionWindow, ...] = Field(default_factory=tuple, max_length=1000)
    active_compaction_window_id: UUID | None = None
    fork_snapshot: ThreadForkSnapshotRecord | None = None
    archive: ThreadArchiveRecord | None = None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def closed_tool_rejections(self) -> Self:
        """每个目录拒绝事实（含Fork继承的）都配有唯一的固定失败结果，否则校验失败。"""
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
        """
        ids: set[UUID] = set()
        compactions: set[UUID] = set()
        previous: UUID | None = None
        for window in self.compaction_windows:
            if (
                window.window_id in ids
                or window.compaction_id in compactions
                or window.previous_window_id != previous
            ):
                raise ValueError("Compaction窗口身份重复或链路不连续")
            ids.add(window.window_id)
            compactions.add(window.compaction_id)
            previous = window.window_id
        if self.active_compaction_window_id != previous:
            raise ValueError("活动Compaction窗口必须指向线性链尾")
        if self.fork_snapshot is not None and self.fork_snapshot.source_thread_id == self.thread_id:
            raise ValueError("Thread不能Fork自身")
        if self.archive is not None and self.archive.archived_event_sequence != self.sequence:
            raise ValueError("归档记录必须位于Thread当前序号")
        for index, turn in enumerate(self.turns):
            if turn.retry_of_turn_id is None:
                continue
            if index == 0 or self.turns[index - 1].turn_id != turn.retry_of_turn_id:
                raise ValueError("Retry来源必须是直接前序Turn")
            source = self.turns[index - 1]
            if source.status not in {
                TurnStatus.FAILED,
                TurnStatus.CANCELLED,
                TurnStatus.INTERRUPTED,
            } or any(
                isinstance(item.content, ToolResultContent) and item.content.outcome == "unknown"
                for item in source.items
            ):
                raise ValueError("Retry来源状态或工具效果不安全")
        return self


# Thread的首个事件（序号1，不绑定Turn）：在给定的Workspace绝对路径上创建空Thread。
class ThreadCreated(ContractModel):
    type: Literal["thread_created"] = "thread_created"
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
    type: Literal["thread_forked"] = "thread_forked"
    workspace: str = Field(min_length=1, max_length=4096)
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
    type: Literal["thread_archived"] = "thread_archived"
    reason: str | None = Field(default=None, min_length=1, max_length=1000)


# 接纳一个新Turn：Thread不能已有活跃Turn，turn_id与request_id在Thread内唯一。execution_mode=deferred
# （v18起）表示只持久化接纳边界、由宿主稍后驱动；retry_of_turn_id（v17起）只能指向最新的Turn。
class TurnStarted(ContractModel):
    type: Literal["turn_started"] = "turn_started"
    request_id: str = Field(min_length=1, max_length=256)
    request_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    retry_of_turn_id: UUID | None = None
    execution_mode: Literal["immediate", "deferred"] = "immediate"
    budget: Budget
    trace_context: TraceContext | None = None


# Turn状态迁移，规则见turn_reducer._change_state；非成功终态必须携带error。reason（v19起；
# tool_rejection v21起）只在CALLING_MODEL回到PREPARING_CONTEXT的模型重入时取normal以外的值。
class TurnStateChanged(ContractModel):
    type: Literal["turn_state_changed"] = "turn_state_changed"
    status: TurnStatus
    error: AgentFailure | None = None
    reason: Literal["normal", "context_overflow", "steering", "tool_rejection"] = "normal"


# 在活跃Turn里开始一条Item；content必须与Turn当前阶段、未结算调用及审批事实相符
# （item_reducer._start_item）。
class ItemStarted(ContractModel):
    type: Literal["item_started"] = "item_started"
    item_id: UUID
    content: ItemContent


# 把一条已开始的Item落到终态，content的可变范围见Item上方的说明。
class ItemFinished(ContractModel):
    type: Literal["item_finished"] = "item_finished"
    item_id: UUID
    status: Literal[ItemStatus.COMPLETED, ItemStatus.FAILED, ItemStatus.CANCELLED]
    content: ItemContent
    error: AgentFailure | None = None


# 一个模型步骤的响应完整结束时报告的用量，每步一次，只能在CALLING_MODEL记录。该步骤有尝试记录时，
# 用量必须等于最后一次成功尝试的用量且不再累加（尝试结算时已记账）；没有尝试记录的旧事件按这里累加。
class UsageRecorded(ContractModel):
    type: Literal["usage_recorded"] = "usage_recorded"
    step: int = Field(ge=1)
    usage: Usage


# 下一模型步骤发给模型的历史视图的检查记录（v13起），只能在PREPARING_CONTEXT为下一步骤记录一次。
# decisions是本步骤新冻结的Tool Result视图决定；Reducer用context.working_set_view.prepare_model_view
# 从Session事实重算并逐字比对。
class ModelHistoryPrepared(ContractModel):
    type: Literal["model_history_prepared"] = "model_history_prepared"
    inspection: ModelHistoryInspectionRecord
    decisions: tuple[ToolResultViewDecision, ...] = Field(default_factory=tuple, max_length=8192)


# 发布一个活动Compaction窗口（v15起）：必须紧跟当前最新一次已摘要的Compaction的结束事件，且在目标
# 步骤的模型历史与Context记录之前；Reducer从Session事实重建窗口并逐字比对。
class CompactionWindowActivated(ContractModel):
    type: Literal["compaction_window_activated"] = "compaction_window_activated"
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
    schema_version: Literal[
        1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22
    ] = 22
    event_id: UUID = Field(default_factory=new_id)
    turn_id: UUID | None = None
    occurred_at: AwareDatetime = Field(default_factory=utc_now)
    payload: EventPayload

    @model_serializer(mode="wrap")
    def serialize_event(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """按schema_version去掉该版本之后才新增的字段，使旧事件的导出符合当时冻结的Schema。"""
        data: dict[str, Any] = handler(self)
        if self.schema_version < 19 and isinstance(self.payload, TurnStateChanged):
            data.get("payload", {}).pop("reason", None)
        if self.schema_version < 18 and isinstance(self.payload, TurnStarted):
            data.get("payload", {}).pop("execution_mode", None)
        if self.schema_version < 17 and isinstance(self.payload, TurnStarted):
            data.get("payload", {}).pop("retry_of_turn_id", None)
        if self.schema_version < 5 and isinstance(self.payload, ModelUsageObserved):
            data.get("payload", {}).pop("billing", None)
        if self.schema_version < 3:
            payload = data.get("payload", {})
            for failure in (payload.get("error"), payload.get("content", {}).get("error")):
                if isinstance(failure, dict):
                    failure.pop("category", None)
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
    thread_id: UUID
    sequence: int = Field(ge=1)


# 模型步骤进行中的一段实时增量：正文片段、推理预览或生成进度行。只在进程内推送给订阅者（如App Server
# 的长轮询缓冲），不写入事件日志；持久文本以Item完成事件为准。进度与预览的item_id是派生身份，不对应
# 持久Item；stream_sequence在同一item_id的增量流内递增。
class ItemDelta(ContractModel):
    thread_id: UUID
    turn_id: UUID
    item_id: UUID
    model_step: int = Field(ge=1)
    stream_sequence: int = Field(ge=1)
    delta: str
