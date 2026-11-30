"""各运行时共享的基础领域合同：合同基类、工具描述、Action状态词汇、审批决定与Trace上下文。

本模块只定义数据形状与校验，不执行策略、审批或状态迁移。它位于依赖图底部：除
`domain.public_output_schema`外不导入本项目的其他模块，任何包都可以导入它。
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from harnessix.domain.public_output_schema import capture_public_output_schema


def utc_now() -> datetime:
    """返回带UTC时区的当前时间；合同里的时间戳字段以它为默认值，不产生无时区的时间。

    Returns:
        时区为`datetime.UTC`的当前时刻（系统墙上时钟，不单调）。
    """
    return datetime.now(UTC)


# 全部数据合同的基类：拒绝未声明的字段（extra="forbid"），实例不可变（frozen）；
# 需要改动时用`model_copy(update=...)`得到新实例。
# pydantic会把类的docstring写进生成的JSON Schema：合同类的说明写在类上方的注释里；
# 已有的docstring已经是Schema的一部分，不要改动。
class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# 一次工具调用的副作用等级，由工具在ToolDescriptor里声明；策略、审批、并行调度和幂等键都按它分支。
# READ_ONLY不改变任何状态，是唯一允许并行调用的等级；IDEMPOTENT_WRITE重复执行不叠加效果；
# NON_IDEMPOTENT_WRITE与DESTRUCTIVE的执行意图必须携带幂等键；DESTRUCTIVE另被可信Action的默认策略
# 直接拒绝。
class EffectClass(StrEnum):
    # 只读：不改变Workspace、外部系统或任何持久状态。
    READ_ONLY = "read_only"
    # 幂等写：改变状态，但以同样参数重复执行不叠加效果。
    IDEMPOTENT_WRITE = "idempotent_write"
    # 非幂等写：重复执行会叠加效果，执行意图必须携带幂等键。
    NON_IDEMPOTENT_WRITE = "non_idempotent_write"
    # 破坏性操作（效果不可逆）：必须携带幂等键，可信Action默认策略直接拒绝。
    DESTRUCTIVE = "destructive"


# 工具声明的风险等级，与EffectClass一起交给策略。可信Action的默认策略对MEDIUM和HIGH要求审批，
# 对CRITICAL直接拒绝；LOW本身不触发审批（是否审批还取决于副作用等级等其他条件）。
class RiskLevel(StrEnum):
    # 低风险：本身不触发审批。
    LOW = "low"
    # 中风险：可信Action默认策略要求审批。
    MEDIUM = "medium"
    # 高风险：可信Action默认策略要求审批。
    HIGH = "high"
    # 极高风险：可信Action默认策略直接拒绝。
    CRITICAL = "critical"


# Action在Session投影里的状态词汇（`agent.models.ProcessActionEffect.status`），合法迁移见
# ALLOWED_ACTION_TRANSITIONS。主线：RECEIVED → VALIDATED → POLICY_EVALUATED →
# （DENIED | PENDING_APPROVAL | READY）→ LEASED → RUNNING →（SUCCEEDED | FAILED | UNKNOWN）。
# UNKNOWN表示效果可能已经提交但结果不确定：只能经RECONCILING核对后落到终态，或转
# MANUAL_INTERVENTION交给人处理，不会回到READY重新执行。
# 可信Action Router的审计状态另用`trusted_actions.contracts.ActionRouteState`，两者不是同一类型。
class ActionStatus(StrEnum):
    # 已收到调用请求，尚未校验参数。
    RECEIVED = "received"
    # 参数已通过校验。
    VALIDATED = "validated"
    # 策略已给出裁决，下一步按裁决进入DENIED、PENDING_APPROVAL或READY。
    POLICY_EVALUATED = "policy_evaluated"
    # 被策略或审批人拒绝，终态，没有执行。
    DENIED = "denied"
    # 等待审批人决定。
    PENDING_APPROVAL = "pending_approval"
    # 可以执行，等待取得执行租约。
    READY = "ready"
    # 已取得执行租约；可以退回READY，这是迁移表里唯一的回退。
    LEASED = "leased"
    # 正在执行。
    RUNNING = "running"
    # 执行成功，终态。
    SUCCEEDED = "succeeded"
    # 确定失败（效果没有发生），终态。
    FAILED = "failed"
    # 效果可能已经发生但结果不确定，只能对账或转人工。
    UNKNOWN = "unknown"
    # 正在向外部系统核对效果是否已经发生。
    RECONCILING = "reconciling"
    # 需要人工处理，终态。
    MANUAL_INTERVENTION = "manual_intervention"


# 不再有后继状态的四个终态（在ALLOWED_ACTION_TRANSITIONS里对应空集合）。
TERMINAL_ACTION_STATUSES = frozenset(
    {
        ActionStatus.DENIED,
        ActionStatus.SUCCEEDED,
        ActionStatus.FAILED,
        ActionStatus.MANUAL_INTERVENTION,
    }
)

# 每个状态允许直接进入的下一状态。Session的Reducer沿这张表判断新观察到的状态能否从上一次
# 观察到的状态到达（允许跨过中间状态），到达不了的观察被拒绝。
# 只有LEASED可以退回READY；RUNNING之后只能进入结果状态。
ALLOWED_ACTION_TRANSITIONS: dict[ActionStatus, frozenset[ActionStatus]] = {
    ActionStatus.RECEIVED: frozenset({ActionStatus.VALIDATED, ActionStatus.FAILED}),
    ActionStatus.VALIDATED: frozenset({ActionStatus.POLICY_EVALUATED, ActionStatus.FAILED}),
    ActionStatus.POLICY_EVALUATED: frozenset(
        {ActionStatus.DENIED, ActionStatus.PENDING_APPROVAL, ActionStatus.READY}
    ),
    ActionStatus.PENDING_APPROVAL: frozenset({ActionStatus.DENIED, ActionStatus.READY}),
    ActionStatus.READY: frozenset({ActionStatus.LEASED}),
    ActionStatus.LEASED: frozenset({ActionStatus.READY, ActionStatus.RUNNING}),
    ActionStatus.RUNNING: frozenset(
        {ActionStatus.SUCCEEDED, ActionStatus.FAILED, ActionStatus.UNKNOWN}
    ),
    ActionStatus.UNKNOWN: frozenset({ActionStatus.RECONCILING, ActionStatus.MANUAL_INTERVENTION}),
    ActionStatus.RECONCILING: frozenset(
        {
            ActionStatus.SUCCEEDED,
            ActionStatus.FAILED,
            ActionStatus.UNKNOWN,
            ActionStatus.MANUAL_INTERVENTION,
        }
    ),
    ActionStatus.DENIED: frozenset(),
    ActionStatus.SUCCEEDED: frozenset(),
    ActionStatus.FAILED: frozenset(),
    ActionStatus.MANUAL_INTERVENTION: frozenset(),
}


# 策略对一次Action的裁决：直接放行、直接拒绝，或先取得审批。
class PolicyDecisionKind(StrEnum):
    # 直接放行，进入READY。
    ALLOW = "allow"
    # 直接拒绝，进入DENIED。
    DENY = "deny"
    # 需要审批，进入PENDING_APPROVAL。
    REQUIRE_APPROVAL = "require_approval"


# 审批人对一份请求的结论，记录在ApprovalDecision与ApprovalRecord里。
class ApprovalOutcome(StrEnum):
    # 批准：请求可以执行。
    APPROVED = "approved"
    # 拒绝：请求不执行。
    REJECTED = "rejected"


class TraceContext(ContractModel):
    """跨进程持久化的 W3C Trace Context。"""

    # W3C `traceparent`头的原文，1 到 128 个字符；本合同不解析其内部格式。
    traceparent: str = Field(min_length=1, max_length=128, description="W3C traceparent")
    # W3C `tracestate`头的原文，最长 512 个字符；没有时为`None`。
    tracestate: str | None = Field(default=None, max_length=512, description="W3C tracestate")


# 一个工具对模型和运行时的完整声明，由各工具运行时的`definitions()`给出。
# 模型看到name、description和input_schema；运行时按其余字段决定审批、并行与恢复方式。
# 工具指纹由整份描述算出：调用记录里的版本、指纹、副作用等级或审批要求与当前描述不一致时，
# 该调用被拒绝执行。
# 校验器保证：只有READ_ONLY工具可以声明并行调用；public_output_schema必须属于闭合的Schema子集。
class ToolDescriptor(ContractModel):
    # 模型调用时使用的工具名。
    name: str
    # 工具版本；与调用记录里的版本不一致时，该调用不能执行。
    version: str
    # 发给模型的工具说明。
    description: str
    # 模型填写参数所依据的JSON Schema。
    input_schema: dict[str, Any]
    # 工具的副作用等级。
    effect_class: EffectClass
    # 工具的风险等级。
    risk_level: RiskLevel
    # 执行意图是否必须携带幂等键。
    requires_idempotency: bool
    # 工具声明的调用是否需要审批；调用记录复制这个值，执行前与当前描述比对。
    requires_approval: bool
    # 结果未知时，工具能否核对外部状态以确定效果是否已经发生。
    supports_reconciliation: bool
    # 同一批调用中能否与其他调用并行执行；只有READ_ONLY工具可以为真，默认为假。
    supports_parallel_calls: bool = False
    # custom来源Action成功输出的公开合同；为None时这类输出的正文不会公开。
    public_output_schema: dict[str, JsonValue] | None = None

    @field_validator("public_output_schema", mode="before")
    @classmethod
    def closed_public_schema(cls, value: object) -> dict[str, JsonValue] | None:
        """新公开授权必须先捕获有界独立副本；缺省不授予custom正文权限。

        `None`原样通过；其他值交给`capture_public_output_schema`校验并复制，不属于闭合Schema
        子集或超过上限时以它的`ValueError`消息拒绝。
        """
        return None if value is None else capture_public_output_schema(value)

    @model_serializer(mode="wrap")
    def preserve_legacy_descriptor(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """旧描述不增加null字段，保持既有Tool、Binding、Route及审批指纹。

        `public_output_schema`为`None`时从序列化结果里删掉这个键，使没有公开Schema的描述序列化
        结果与加入该字段之前相同，已持久化的指纹仍然有效。
        """
        result: dict[str, Any] = handler(self)
        if self.public_output_schema is None:
            result.pop("public_output_schema", None)
        return result

    @model_validator(mode="after")
    def parallel_calls_are_read_only(self) -> Self:
        """只有只读工具可以声明并行调用，否则以“只有只读工具可以声明并行调用”拒绝。"""
        if self.supports_parallel_calls and self.effect_class is not EffectClass.READ_ONLY:
            raise ValueError("只有只读工具可以声明并行调用")
        return self


# 审批人提交的决定：结论、审批主体和可选理由。
# 它是输入；运行时核对请求指纹后转成ApprovalRecord持久化。
class ApprovalDecision(ContractModel):
    # 审批结论。
    outcome: ApprovalOutcome
    # 审批主体的标识，1 到 256 个字符。
    actor: str = Field(min_length=1, max_length=256)
    # 审批理由，最长 2000 个字符；没有给出时为`None`。
    reason: str | None = Field(default=None, max_length=2000)


# 已生效的审批记录：写入Session事件（审批Item的decision）和执行计划的审批检查点。
# 比ApprovalDecision多出被审批请求的指纹和决定时间，用来证明这个决定针对的正是那一份请求内容。
class ApprovalRecord(ContractModel):
    # 审批结论。
    outcome: ApprovalOutcome
    # 审批主体的标识，取自`ApprovalDecision.actor`。
    actor: str
    # 审批理由；没有时为`None`。
    reason: str | None = None
    # 被审批请求内容的指纹；与当前请求不一致的记录不能用来放行。
    request_fingerprint: str
    # 决定生效的时刻（UTC），默认取创建记录时的当前时间。
    decided_at: datetime = Field(default_factory=utc_now)
