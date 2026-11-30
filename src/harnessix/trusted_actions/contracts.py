"""统一可信Action路由的数据合同：Tool绑定、调用、Route计划、执行结果、审计事件与状态机词汇。

一条Route的一生：规划把一次调用冻结为`ActionRoutePlan`，按策略落在`denied`、`pending_approval`
或`ready`；批准后经Claim进入`running`；执行器给出确定结论则到`succeeded`或`failed`，写效果可能
已发生但无法确定则到`unknown`，此后只能经`reconciling`对账，对不出结论的转`manual_intervention`
交人工处置。合法迁移见`ALLOWED_ROUTE_TRANSITIONS`。

合同都是冻结的严格模型。摘要字段（`binding_digest`、`fingerprint`、`digest`）由本模块的函数计算，
并在各自的校验器里复核：改动任一字段后对象不再能通过校验。

本模块不负责：持久化与状态迁移（`store.py`、`transition_store.py`）、策略判定（`policy.py`）、
执行与对账（`operation_router.py`）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from harnessix.domain.models import (
    ApprovalOutcome,
    EffectClass,
    RiskLevel,
    utc_now,
)
from harnessix.execution.contracts import (
    ExecutionContract,
    ExecutionPlanV2,
    ToolSourceKind,
    canonical_digest,
)
from harnessix.tools.contracts import Revision

# Action声明要触碰的资源种类与访问方式；合法组合由CanonicalActionResource的校验器限定。
ActionResourceKind = Literal[
    "workspace",
    "process",
    "network",
    "secret",
    "git_ref",
    "external",
]
# Action对资源的访问方式：`read`读取，`write`写入，`execute`执行，`connect`建立网络连接，
# `use`使用Secret，`update`更新Git引用。每种资源允许的访问方式见
# `CanonicalActionResource.compatible_kind_and_access`。
ActionResourceAccess = Literal["read", "write", "execute", "connect", "use", "update"]
# 执行结果不确定时，Tool的副作用靠什么核对：
# none——只读Tool，没有副作用需要核对；
# durable_ledger——执行器自己有持久账本（例如Workspace事务账本），对账读这份账本；
# external_reconcile——效果发生在外部系统，计划携带external_action_id供执行器向外部核对。
RecoveryMode = Literal["none", "durable_ledger", "external_reconcile"]
# Route的状态。unknown表示写效果可能已经发生但无法确定：只能对账，绝不重新执行。
ActionRouteState = Literal[
    "denied",
    "pending_approval",
    "ready",
    "running",
    "succeeded",
    "failed",
    "unknown",
    "reconciling",
    "manual_intervention",
]
# 执行器（首次执行或对账）给出的结论，与Route的同名状态一一对应。
ReconciliationConclusion = Literal["succeeded", "failed", "unknown", "manual_intervention"]

# 不再有任何迁移的状态：`ALLOWED_ROUTE_TRANSITIONS`里这四个状态的允许迁入集合都为空。
TERMINAL_ROUTE_STATES = frozenset({"denied", "succeeded", "failed", "manual_intervention"})

# 执行前复核发现批准时绑定的事实已变化：Workspace，或计划冻结的执行事实（升级改变了Owner实现、
# 沙箱或容器引擎变化等）；此时计划尚未执行（ADR 0142）。
STALE_PLAN_CODE = "execution_plan_stale"
# 本轮在调用开始前结束：计划从未规划、仍待审批或已批准未Claim，确定没有效果（Beta Issue #37）。
UNSTARTED_PLAN_CODE = "action_not_started"
# Route状态机：键是当前状态，值是允许迁入的状态。Store在每次迁移时据此拒绝非法迁移，
# 因此“终态不可离开”“unknown不能回到running”由这张表保证，而不是由调用方自觉。
# 初始状态不经过这张表：`SQLiteActionAuditStore.save_plan`按策略决定写入`denied`（策略拒绝，
# 错误码是策略的`reason_code`）、`pending_approval`（需要审批）或`ready`（策略放行）。
# 表外的迁移由`transition_store._transition_in_transaction`以`action_route_transition`拒绝；
# 当前状态与调用方预期不符时以`action_route_conflict`拒绝。两种拒绝都回滚整个事务，Route状态不变。
ALLOWED_ROUTE_TRANSITIONS: dict[str, frozenset[str]] = {
    # `TrustedActionRouter.decide`记录批准时迁到`ready`；记录拒绝时迁到`denied`，错误码
    # `approval_rejected`。本轮结束时仍未获批的调用也经`decide`以系统身份拒绝。
    "pending_approval": frozenset({"ready", "denied"}),
    # ready→running：`claim_operation(phase="execute")`在调用执行器之前原子提交。
    # ready→failed只用于尚未Claim、确定没有效果的结束：执行前复核发现计划已过期（STALE_PLAN_CODE），
    # 或本轮在Claim前结束（UNSTARTED_PLAN_CODE）。
    "ready": frozenset({"running", "failed"}),
    # `complete_operation`提交执行器的结论；宿主中断后`interrupt_operation`把遗留的`running`
    # 收敛为`unknown`（错误码`host_interrupted`）。
    "running": frozenset({"succeeded", "failed", "unknown"}),
    # unknown→reconciling：`claim_operation(phase="reconcile")`开始一次对账。
    # unknown→manual_intervention：Tool不支持对账（`reconciliation_not_supported`），
    # 或对账尝试已用尽（`reconciliation_attempts_exhausted`）。
    "unknown": frozenset({"reconciling", "manual_intervention"}),
    # `complete_operation`提交对账结论；对账超时、取消、执行器异常与宿主中断都回到`unknown`。
    "reconciling": frozenset({"succeeded", "failed", "unknown", "manual_intervention"}),
    "denied": frozenset(),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "manual_intervention": frozenset(),
}


# 一项规范化的Action资源：“这次调用以何种方式触碰什么”。由Tool的Resolver在规划时声明，
# 策略据其种类与访问方式判定风险，Route计划与审计事件以资源集合的摘要绑定它们。
# 标识与属性只以SHA-256出现，合同不携带路径、命令或地址原文。
# 校验器限定资源种类与访问方式的合法组合。
class CanonicalActionResource(ExecutionContract):
    # 合同版本标识，固定值；对应`spec/action-resource-v1.schema.json`。
    spec_version: Literal["harnessix.action-resource/v1"] = "harnessix.action-resource/v1"
    # 资源种类，取值见`ActionResourceKind`。
    kind: ActionResourceKind
    # 本次调用对该资源的访问方式，必须是`kind`允许的一种。
    access: ActionResourceAccess
    # 资源标识（如Workspace路径、外部服务ID）的规范JSON摘要。
    identifier_sha256: Revision
    # 本次操作在该资源上的属性（如操作类型、期望摘要、权限）的规范JSON摘要。
    attributes_sha256: Revision

    @model_validator(mode="after")
    def compatible_kind_and_access(self) -> Self:
        """校验访问方式属于该资源种类允许的集合，例如process只能execute、network只能connect。"""
        allowed: dict[str, frozenset[str]] = {
            "workspace": frozenset({"read", "write", "execute"}),
            "process": frozenset({"execute"}),
            "network": frozenset({"connect"}),
            "secret": frozenset({"use"}),
            "git_ref": frozenset({"read", "update"}),
            "external": frozenset({"read", "write"}),
        }
        if self.access not in allowed[self.kind]:
            raise ValueError("Action资源类型与访问模式不兼容")
        return self


# 宿主为一个Tool签发的可信绑定：来源、版本、描述指纹、输入Schema摘要、效果类别、风险等级、
# 恢复方式与执行器身份。由注册该Tool的宿主代码经build_trusted_tool_binding构造；Router注册时保存，
# 规划时整体冻结进ActionRoutePlan，执行前要求注册表里的绑定与计划里的完全相同。
# 效果类别与风险等级只来自这里：策略不读取模型或调用方自报的风险。
# 校验器保证：只读Tool的recovery_mode是none，有副作用的Tool必须声明一种恢复方式；
# binding_digest等于其余字段的规范摘要。
class TrustedToolBinding(ExecutionContract):
    # 合同版本标识，固定值；对应`spec/trusted-tool-binding-v1.schema.json`。
    spec_version: Literal["harnessix.trusted-tool-binding/v1"] = "harnessix.trusted-tool-binding/v1"
    # 来源种类：`builtin`、`mcp`、`skill`、`hook`或`custom`；(source, source_id, tool)是Router
    # 注册表的键。
    source: ToolSourceKind
    # 该来源内的稳定ID，例如MCP Server或Skill目录的ID；1～256个字符，不能是纯空白。
    source_id: str = Field(min_length=1, max_length=256)
    # 模型与注册表使用的Tool名：字母开头，只含字母、数字、`_`、`.`、`-`，最长256个字符。
    tool: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,255}$")
    # Tool的逻辑版本，1～128个字符且不能是纯空白；调用携带的版本必须与它相同。
    tool_version: str = Field(min_length=1, max_length=128)
    # 模型可见Tool描述的指纹；描述有任何变化即视为另一份合同，旧计划与旧批准不再适用。
    tool_fingerprint: Revision
    # 输入Schema的规范JSON摘要；`TrustedActionRouter.register_many`要求它等于注册时实际Schema
    # 的摘要，否则以`trusted_tool_schema_mismatch`拒绝注册。
    input_schema_sha256: Revision
    # 效果类别：只读、幂等写、非幂等写或破坏性；只由宿主声明，默认风险策略据此判定。
    effect_class: EffectClass
    # 风险等级：低、中、高或关键；只由宿主声明，默认风险策略据此判定拒绝、审批或放行。
    risk_level: RiskLevel
    # 结果不确定时的核对方式，取值见`RecoveryMode`；只读Tool必须是`none`，其余Tool不能是`none`。
    recovery_mode: RecoveryMode
    # 执行器的稳定身份；写入审计事件，部分策略与公开输出合同按它识别产品内置执行器。
    executor_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,127}$")
    # 除本字段外全部字段的规范JSON摘要（`trusted_tool_binding_digest`）；任一字段被替换后，
    # 校验器因摘要不符而拒绝。它只防静默替换，不是签名。
    binding_digest: Revision

    @model_validator(mode="after")
    def secure_recovery_contract(self) -> Self:
        """校验来源与版本非空白、恢复方式与效果类别相符，以及binding_digest与其余字段一致。"""
        if not self.source_id.strip() or not self.tool_version.strip():
            raise ValueError("Tool来源与版本不能为空白")
        if self.effect_class is EffectClass.READ_ONLY and self.recovery_mode != "none":
            raise ValueError("只读Tool不应声明副作用恢复")
        if self.effect_class is not EffectClass.READ_ONLY and self.recovery_mode == "none":
            raise ValueError("写入Tool必须声明可核对恢复边界")
        if (
            self.recovery_mode == "external_reconcile"
            and self.effect_class is EffectClass.READ_ONLY
        ):
            raise ValueError("外部对账只适用于写入Tool")
        if self.binding_digest != trusted_tool_binding_digest(self):
            raise ValueError("Trusted Tool绑定摘要不一致")
        return self


def trusted_tool_binding_digest(binding: TrustedToolBinding) -> str:
    """计算绑定除`binding_digest`外全部字段的规范JSON摘要。

    Args:
        binding: 要计算摘要的绑定；可以是`model_construct`构造、尚未校验的对象。

    Returns:
        64 位小写十六进制的SHA-256摘要，即`binding_digest`应有的值。
    """
    return canonical_digest(
        binding.model_dump(mode="json", exclude={"binding_digest"}, warnings="error")
    )


def build_trusted_tool_binding(
    *,
    source: ToolSourceKind,
    source_id: str,
    tool: str,
    tool_version: str,
    tool_fingerprint: str,
    input_schema_sha256: str,
    effect_class: EffectClass,
    risk_level: RiskLevel,
    recovery_mode: RecoveryMode,
    executor_id: str,
) -> TrustedToolBinding:
    """由宿主给定的字段构造一个已校验的Tool绑定，并填入正确的`binding_digest`。

    宿主代码都应经这里构造绑定，不要自己计算摘要。

    流程：
    1. 用`model_construct`构造未校验的候选对象，摘要先填64个`0`占位；
    2. 对候选对象计算`trusted_tool_binding_digest`；
    3. 用候选字段与算出的摘要经完整校验构造正式对象；校验失败时抛出`ValidationError`，
       未校验的候选对象不离开本函数。

    Args:
        source: 来源种类，`builtin`、`mcp`、`skill`、`hook`或`custom`。
        source_id: 来源内的稳定ID，1～256个字符，不能是纯空白。
        tool: Tool名，字母开头，只含字母、数字、`_`、`.`、`-`，最长256个字符。
        tool_version: Tool的逻辑版本，1～128个字符，不能是纯空白。
        tool_fingerprint: 模型可见Tool描述的指纹，64位小写十六进制。
        input_schema_sha256: 输入Schema的规范JSON摘要，64位小写十六进制。
        effect_class: 效果类别。
        risk_level: 风险等级。
        recovery_mode: 结果不确定时的核对方式；只读Tool必须是`none`，其余Tool不能是`none`。
        executor_id: 执行器的稳定身份，小写字母开头，只含小写字母、数字、`_`、`.`、`-`，
            最长128个字符。

    Returns:
        通过全部校验、`binding_digest`正确的绑定。

    Raises:
        pydantic.ValidationError: 字段不合法，或恢复方式与效果类别不相符
            （只读Tool声明了恢复方式，或有副作用的Tool声明为`none`）。
    """
    # 先用未校验的对象算出摘要，再经完整校验构造正式对象；未校验的对象不离开本函数。
    candidate = TrustedToolBinding.model_construct(
        _fields_set=None,
        source=source,
        source_id=source_id,
        tool=tool,
        tool_version=tool_version,
        tool_fingerprint=tool_fingerprint,
        input_schema_sha256=input_schema_sha256,
        effect_class=effect_class,
        risk_level=risk_level,
        recovery_mode=recovery_mode,
        executor_id=executor_id,
        binding_digest="0" * 64,
    )
    return TrustedToolBinding(
        **candidate.model_dump(exclude={"binding_digest"}),
        binding_digest=trusted_tool_binding_digest(candidate),
    )


# 一次Tool调用的请求：哪个来源、按哪份Tool合同、以什么参数调用。Agent网关从持久的线程、轮次与
# 调用身份导出invocation_id与幂等键（agent_gateway_invocation.py），不接受模型提供的计划或幂等
# 身份；扩展经ExtensionActionPort提交，来源由端口固定。Router规划时消费它：同一invocation_id
# 只对应一份计划，重复提交返回原计划。校验器只拒绝空白的来源、版本与幂等键。
class CodingActionInvocation(ExecutionContract):
    # 合同版本标识，固定值；对应`spec/coding-action-invocation-v1.schema.json`。
    spec_version: Literal["harnessix.coding-action-invocation/v1"] = (
        "harnessix.coding-action-invocation/v1"
    )
    # 同时是Route计划与Execution Plan的plan_id。
    invocation_id: UUID = Field(default_factory=uuid4)
    # 以下五个字段指明要调用的Tool，取值规则与`TrustedToolBinding`的同名字段相同。
    # Router按(source, source_id, tool)查注册表，找不到时以`trusted_tool_not_registered`拒绝。
    source: ToolSourceKind
    # 来源内的稳定ID，不能是纯空白。
    source_id: str = Field(min_length=1, max_length=256)
    # Tool名。
    tool: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,255}$")
    # 调用方认定的Tool版本；与注册绑定不同时以`trusted_tool_contract_changed`拒绝规划。
    tool_version: str = Field(min_length=1, max_length=128)
    # 调用方看到的Tool描述指纹；与注册绑定不同时以`trusted_tool_contract_changed`拒绝规划。
    tool_fingerprint: Revision
    # 调用参数（JSON对象），不可信；规划时先检查字段名里的疑似明文凭据，再按注册的输入合同
    # 解码并规范化。缺省为空对象。
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    # 非幂等写与破坏性Tool必须提供，否则规划拒绝。
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def non_blank_identity(self) -> Self:
        """校验来源ID、Tool版本与幂等键（若有）不是纯空白。"""
        if not self.source_id.strip() or not self.tool_version.strip():
            raise ValueError("Action调用来源与版本不能为空白")
        if self.idempotency_key is not None and not self.idempotency_key.strip():
            raise ValueError("幂等键不能为空白")
        return self


# 一次调用被冻结后的完整计划：调用、Tool绑定、规范资源，以及Execution Plan（Workspace快照、环境、
# Secret版本、Sandbox、策略决定、能力证据）。由planning.plan_action在规划时构造并写入审计库，
# 此后不可变：审批、执行、对账与恢复都只引用这一份，Router的批准检查点绑定其中
# Execution Plan的指纹。
# 校验器保证：资源按规范顺序排列且唯一；调用、绑定与Execution Intent描述同一个Tool、同一组参数、
# 同一效果类别与风险等级，plan_id等于invocation_id；只有external_reconcile的Tool带
# external_action_id；resources_sha256与fingerprint同内容一致。
class ActionRoutePlan(ExecutionContract):
    # 合同版本标识，固定值；第2版见`versioned_contracts.ActionRoutePlanV2`。
    spec_version: Literal["harnessix.action-route-plan/v1"] = "harnessix.action-route-plan/v1"
    # 规范化之后的调用请求；其中`arguments`是解码后再导出的规范JSON参数。
    invocation: CodingActionInvocation
    # 规划时注册表里的Tool绑定；执行与对账前要求注册表里的绑定仍与它完全相同。
    binding: TrustedToolBinding
    # Resolver声明的规范资源，按(种类, 访问方式, 标识摘要, 属性摘要)排序且不重复，最多512项。
    resources: tuple[CanonicalActionResource, ...] = Field(max_length=512)
    # 全部资源身份（种类、访问方式、两个摘要）的规范摘要；每条审计事件都带着它。
    resources_sha256: Revision
    # 不可变的Execution Plan：Workspace快照、环境摘要、Secret版本、Sandbox、策略决定与能力证据；
    # 它的`plan_id`等于`invocation.invocation_id`，批准检查点绑定它的`fingerprint`。
    execution: ExecutionPlanV2
    # 外部效果的稳定身份，由调用ID与绑定摘要确定性导出；执行器返回的结论必须带回同一个值。
    external_action_id: UUID | None = None
    # 除本字段外全部字段的规范JSON摘要（`action_route_plan_fingerprint`）。
    fingerprint: Revision

    @model_validator(mode="after")
    def complete_route_binding(self) -> Self:
        """校验资源规范排序且唯一，调用、绑定与Execution Plan描述同一意图，摘要与指纹一致。"""
        identities = [
            (item.kind, item.access, item.identifier_sha256, item.attributes_sha256)
            for item in self.resources
        ]
        if identities != sorted(identities) or len(set(identities)) != len(identities):
            raise ValueError("Action资源必须规范排序且唯一")
        # `recovery_mode`为`external_reconcile`的Tool必须带`external_action_id`，其余Tool必须不带。
        is_externally_reconciled = self.binding.recovery_mode == "external_reconcile"
        is_consistent = (
            _is_invocation_consistent(self)
            and _is_intent_consistent(self)
            and self.resources_sha256 == canonical_digest(identities)
            and is_externally_reconciled == (self.external_action_id is not None)
            and self.fingerprint == action_route_plan_fingerprint(self)
        )
        if not is_consistent:
            raise ValueError("Action Route Plan绑定事实不一致")
        return self


def _is_invocation_consistent(plan: ActionRoutePlan) -> bool:
    """判断计划ID就是调用ID，且调用与绑定指向同一来源、同一Tool的同一版本与指纹。

    Args:
        plan: 正在校验的Route计划，由`ActionRoutePlan.complete_route_binding`传入。

    Returns:
        五项（计划ID、来源三元组、版本、指纹）全部相同时为True，否则为False。
    """
    invocation = plan.invocation
    binding = plan.binding
    return (
        plan.execution.plan_id == invocation.invocation_id
        and (invocation.source, invocation.source_id, invocation.tool)
        == (binding.source, binding.source_id, binding.tool)
        and invocation.tool_version == binding.tool_version
        and invocation.tool_fingerprint == binding.tool_fingerprint
    )


def _is_intent_consistent(plan: ActionRoutePlan) -> bool:
    """判断Execution Intent与绑定、调用描述的是同一次调用。

    Execution Intent必须与绑定描述同一Tool、效果类别与风险等级，并带着调用的同一组参数与
    幂等键；效果类别与风险等级因此只能来自宿主绑定，不能来自调用方。

    Args:
        plan: 正在校验的Route计划，由`ActionRoutePlan.complete_route_binding`传入。

    Returns:
        全部字段一致时为True，否则为False。
    """
    intent = plan.execution.intent
    invocation = plan.invocation
    binding = plan.binding
    return (
        intent.source == binding.source
        and intent.source_id == binding.source_id
        and intent.tool == binding.tool
        and intent.tool_version == binding.tool_version
        and intent.tool_fingerprint == binding.tool_fingerprint
        and intent.arguments == invocation.arguments
        and intent.effect_class is binding.effect_class
        and intent.risk_level is binding.risk_level
        and intent.idempotency_key == invocation.idempotency_key
    )


def action_route_plan_fingerprint(plan: ActionRoutePlan) -> str:
    """计算Route计划除`fingerprint`外全部字段的规范JSON摘要。

    Args:
        plan: 要计算指纹的Route计划（第1版或第2版）。

    Returns:
        64 位小写十六进制的SHA-256摘要，即`fingerprint`应有的值。
    """
    return canonical_digest(plan.model_dump(mode="json", exclude={"fingerprint"}, warnings="error"))


# 执行器对一次执行或对账给出的结论。由TrustedActionExecutor返回；Router先做有界校验与公开失败码
# 归一，再按kind推进Route状态并把摘要写入审计事件，网关据它生成Tool Result。
# unknown表示写效果可能已发生但无法确定；manual_intervention只能由对账给出，首次执行不得返回。
# 校验器保证：成功不带error_code，其余结论必须带。
class ActionExecutionOutcome(ExecutionContract):
    # 合同版本标识，固定值；对应`spec/action-execution-outcome-v1.schema.json`。
    spec_version: Literal["harnessix.action-execution-outcome/v1"] = (
        "harnessix.action-execution-outcome/v1"
    )
    # 结论种类，也是提交后Route的新状态：`succeeded`、`failed`、`unknown`或`manual_intervention`。
    kind: ReconciliationConclusion
    # 给模型的结构化结果；审计只记录它的摘要，不保存正文。
    output: JsonValue | None = None
    # 执行器声明的完整输出存档（Artifact）的摘要。
    artifact_sha256: Revision | None = None
    # 必须等于计划的external_action_id（包括同为空）。
    external_action_id: UUID | None = None
    # 失败、未知或转人工的原因码：小写字母开头，只含小写字母、数字与`_`，最长128个字符；
    # `kind`为`succeeded`时必须为None，其余结论必须有值。
    error_code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,127}$")

    @model_validator(mode="after")
    def terminal_shape(self) -> Self:
        """校验error_code当且仅当结论不是succeeded时存在。"""
        if (self.kind == "succeeded") == (self.error_code is not None):
            raise ValueError("Action执行结果与错误字段不一致")
        return self


# Route的一次状态迁移，也是审计哈希链上的一环。由Store在迁移的同一SQLite事务里追加，只增不改：
# 第1条记录规划结果（没有前一状态），之后每条的previous_digest等于前一条的digest。
# 事件只携带摘要与分类码，不含参数、输出正文或路径；审批人只留SHA-256。
# 校验器保证：首条没有前驱、其余必须有；审批结果与审批人摘要同时出现或同时为空；digest与内容一致。
class ActionAuditEvent(ExecutionContract):
    # 合同版本标识，固定值；对应`spec/action-audit-event-v1.schema.json`。
    spec_version: Literal["harnessix.action-audit-event/v1"] = "harnessix.action-audit-event/v1"
    # 事件所属计划的ID；Store读取时要求它等于所读计划的ID。
    plan_id: UUID
    # 事件所属计划的`fingerprint`；Store读取时要求它等于当前计划的指纹。
    plan_fingerprint: Revision
    # 同一计划内从1起连续编号，上限256。
    sequence: int = Field(ge=1, le=256)
    # 迁移前的状态；第1条事件记录规划结果，没有前一状态，为None。
    from_state: ActionRouteState | None
    # 迁移后的状态。
    to_state: ActionRouteState
    # 计划的resources_sha256。
    resource_sha256: Revision
    # 规划时策略决定的ID，取自`plan.execution.policy.policy_id`。
    policy_id: str = Field(min_length=1, max_length=256)
    # 规划时策略的版本，取自`plan.execution.policy.version`。
    policy_version: str = Field(min_length=1, max_length=128)
    # 审批结果；只有`decide`引起的迁移带值，与`approval_actor_sha256`同时有值或同时为None。
    approval_outcome: ApprovalOutcome | None = None
    # 审批人标识原文的规范JSON摘要；事件不保存审批人原文。
    approval_actor_sha256: Revision | None = None
    # 绑定的执行器身份；Claim、提交结论、宿主中断与对账尝试用尽的迁移写入。其余迁移（规划、
    # 审批、计划过期、未开始即结束、不支持对账）为None。
    executor_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_.-]{0,127}$")
    # 终态输出及其存档的摘要；网关公布正文前用它们核对执行器重建的内容。
    output_sha256: Revision | None = None
    # 执行器声明的完整输出存档（Artifact）的摘要；没有存档时为None。
    artifact_sha256: Revision | None = None
    # 计划的外部Action身份；只有`external_reconcile`的Tool有值。
    external_action_id: UUID | None = None
    # 迁移的原因码，例如策略拒绝时的`reason_code`、审批拒绝的`approval_rejected`、执行器结论的
    # 错误码、宿主中断的`host_interrupted`；Claim、成功与批准迁移为None。
    error_code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,127}$")
    # 本次迁移由对账得出时的结论。
    reconciliation: ReconciliationConclusion | None = None
    # 迁移发生的时间（带时区）；缺省取构造时的UTC时间，审批迁移取批准检查点记录的决定时间。
    occurred_at: AwareDatetime = Field(default_factory=utc_now)
    # 前一条事件的`digest`；第1条为None，其余必须有值，把事件连成哈希链。
    previous_digest: Revision | None = None
    # 除本字段外全部字段的规范JSON摘要（`action_audit_event_digest`）。
    digest: Revision

    @model_validator(mode="after")
    def complete_audit_event(self) -> Self:
        """校验哈希链位置（首条无前驱、其余有）、审批字段成对出现，以及digest与其余字段一致。"""
        if self.sequence == 1:
            chain_valid = self.from_state is None and self.previous_digest is None
        else:
            chain_valid = self.from_state is not None and self.previous_digest is not None
        approval_valid = (self.approval_outcome is None) == (self.approval_actor_sha256 is None)
        if not chain_valid or not approval_valid or self.digest != action_audit_event_digest(self):
            raise ValueError("Action审计事件链无效")
        return self


def action_audit_event_digest(event: ActionAuditEvent) -> str:
    """计算审计事件除`digest`外全部字段的规范JSON摘要。

    Args:
        event: 要计算摘要的审计事件；可以是`model_construct`构造、尚未校验的对象。

    Returns:
        64 位小写十六进制的SHA-256摘要，即`digest`应有的值。
    """
    return canonical_digest(event.model_dump(mode="json", exclude={"digest"}, warnings="error"))


# Route的当前投影：不可变计划加上当前状态、已发生的迁移数与最后一条审计事件的摘要。
# 由Store读取时组装并与最后一条审计事件核对；Router与网关据state决定下一步。
# 它不是独立事实：状态只能经Store的迁移改变，每次迁移都追加一条审计事件。
class ActionRouteSnapshot(ExecutionContract):
    # 合同版本标识，固定值；第2版见`versioned_contracts.ActionRouteSnapshotV2`。
    spec_version: Literal["harnessix.action-route-snapshot/v1"] = (
        "harnessix.action-route-snapshot/v1"
    )
    # 不可变的Route计划。
    plan: ActionRoutePlan
    # Route的当前状态，等于最后一条审计事件的`to_state`。
    state: ActionRouteState
    # 已追加的审计事件条数，等于最后一条事件的`sequence`。
    sequence: int = Field(ge=1, le=256)
    # 最后一条审计事件的`digest`。
    last_event_digest: Revision
    # 投影最后一次被写入的时间（带时区的UTC时间）：规划保存或最近一次状态迁移。
    updated_at: AwareDatetime


def build_audit_event(
    plan: ActionRoutePlan,
    *,
    sequence: int,
    from_state: ActionRouteState | None,
    to_state: ActionRouteState,
    previous_digest: str | None,
    approval_outcome: ApprovalOutcome | None = None,
    approval_actor: str | None = None,
    executor_id: str | None = None,
    output_sha256: str | None = None,
    artifact_sha256: str | None = None,
    external_action_id: UUID | None = None,
    error_code: str | None = None,
    reconciliation: ReconciliationConclusion | None = None,
    occurred_at: datetime | None = None,
) -> ActionAuditEvent:
    """为计划构造哈希链上的下一条审计事件，并填入正确的`digest`。

    计划身份、资源摘要与策略ID、版本取自`plan`。本函数不写库：由Store在状态迁移的同一事务里
    追加返回的事件。

    Args:
        plan: 事件所属的Route计划。
        sequence: 事件序号，首条为1，上限256。
        from_state: 迁移前的状态；首条为None。
        to_state: 迁移后的状态。
        previous_digest: 前一条事件的`digest`；首条为None。
        approval_outcome: 审批结果；只有审批引起的迁移传入，必须与`approval_actor`同时给出。
        approval_actor: 审批人标识原文；事件里只保存它的规范JSON摘要。None表示不是审批迁移。
        executor_id: 绑定的执行器身份；None表示本次迁移不涉及执行器。
        output_sha256: 结论输出的规范JSON摘要；结论不带输出时为None。
        artifact_sha256: 执行器声明的输出存档摘要；没有存档时为None。
        external_action_id: 计划的外部Action身份；不是外部对账Tool时为None。
        error_code: 迁移的原因码；成功与批准迁移为None。
        reconciliation: 本次迁移由对账得出时的结论；其余迁移为None。
        occurred_at: 事件时间，缺省取当前UTC时间。

    Returns:
        `digest`已正确填入、通过全部校验的审计事件。

    Raises:
        pydantic.ValidationError: 字段不合法，序号与前驱不匹配，或审批结果与审批人没有成对给出。
    """
    # 审批人原文不进入事件，只保存摘要；先构造未校验的候选对象算出摘要，再经完整校验构造正式事件。
    actor_digest = canonical_digest(approval_actor) if approval_actor is not None else None
    candidate = ActionAuditEvent.model_construct(
        _fields_set=None,
        plan_id=plan.execution.plan_id,
        plan_fingerprint=plan.fingerprint,
        sequence=sequence,
        from_state=from_state,
        to_state=to_state,
        resource_sha256=plan.resources_sha256,
        policy_id=plan.execution.policy.policy_id,
        policy_version=plan.execution.policy.version,
        approval_outcome=approval_outcome,
        approval_actor_sha256=actor_digest,
        executor_id=executor_id,
        output_sha256=output_sha256,
        artifact_sha256=artifact_sha256,
        external_action_id=external_action_id,
        error_code=error_code,
        reconciliation=reconciliation,
        occurred_at=occurred_at or utc_now(),
        previous_digest=previous_digest,
        digest="0" * 64,
    )
    return ActionAuditEvent(
        **candidate.model_dump(exclude={"digest"}),
        digest=action_audit_event_digest(candidate),
    )
