"""统一可信Action路由的入口：Tool注册表、规划、审批、执行、对账与扩展的受限端口。

模型的一次Tool Call要产生效果，必须依次经过：规划（冻结Tool绑定、参数、资源、Workspace快照、
Sandbox与策略决定）、审批（策略要求时）、执行前复核、Claim、执行器。本模块定义这条路径上的对象
与入口；规划算法在`planning.py`，执行与对账的期限、取消和结果归类在`operation_router.py`，
持久化在`store.py`。

本模块不负责：把Agent的调用映射到Router（`agent_gateway*.py`），公开输出与错误的归一
（`public_outcomes.py`、`public_errors.py`）。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol, cast
from uuid import UUID

from pydantic import BaseModel, JsonValue, ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import (
    ApprovalDecision,
    ApprovalOutcome,
    ApprovalRecord,
    PolicyDecisionKind,
    utc_now,
)
from harnessix.execution.contracts import (
    ExecutionApprovalCheckpoint,
    ExecutionCapabilityEvidenceV2,
    SandboxBindingV2,
    SecretVersionBinding,
    ToolSourceKind,
    canonical_digest,
    execution_is_approved,
)
from harnessix.execution.store import SQLiteExecutionPlanStore
from harnessix.trusted_actions.agent_gateway_invocation import AgentActionPreparer
from harnessix.trusted_actions.contracts import (
    ActionAuditEvent,
    ActionExecutionOutcome,
    ActionResourceAccess,
    ActionResourceKind,
    ActionRoutePlan,
    ActionRouteSnapshot,
    ActionRouteState,
    CanonicalActionResource,
    CodingActionInvocation,
    TrustedToolBinding,
)
from harnessix.trusted_actions.operation_router import (
    execute_action,
    reconcile_action,
    recover_interrupted_action,
    recover_interrupted_actions,
)
from harnessix.trusted_actions.planning import (
    canonical_json_object,
    decode_persisted_action_arguments,
    plan_action,
)
from harnessix.trusted_actions.policy import DefaultCodingRiskPolicy
from harnessix.trusted_actions.store import SQLiteActionAuditStore
from harnessix.workspace.contracts import ResourceAccess, WorkspaceResourceRequest
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2
from harnessix.workspace.snapshot_ports import WorkspacePureProgressFactory, WorkspaceSnapshotPorts
from harnessix.workspace.snapshot_verification import verify_host_workspace_snapshot


def canonical_action_resource(
    *,
    kind: ActionResourceKind,
    access: ActionResourceAccess,
    identifier: object,
    attributes: object = (),
) -> CanonicalActionResource:
    """由资源标识与属性的原文构造规范资源；两者只以规范JSON摘要进入合同。

    Args:
        kind: 资源种类。
        access: 访问方式，须与种类相容。
        identifier: 资源标识，例如`{"location": "workspace", "path": ...}`。
        attributes: 本次操作在该资源上的属性，缺省为空。

    Raises:
        KernelError: `action_resource_invalid`，种类与访问方式不相容。
    """
    try:
        return CanonicalActionResource(
            kind=kind,
            access=access,
            identifier_sha256=canonical_digest(identifier),
            attributes_sha256=canonical_digest(attributes),
        )
    except ValidationError:
        raise KernelError("action_resource_invalid", "Action规范资源无效") from None


@dataclass(frozen=True, slots=True)
class ActionPlanningContext:
    """规划一次调用时由宿主提供的执行环境；这些值随计划冻结，模型参数不能改变其中任何一项。

    Attributes:
        workspace_root: Workspace根目录。
        sandbox: 本次执行使用的Sandbox绑定。
        capabilities: 宿主的执行能力证据。
        cwd: 相对Workspace根的工作目录。
        environment: 注入执行环境的变量；计划只保存各值的摘要。
        secrets: 注入的Secret版本绑定，不含Secret值。
        external_roots: Workspace之外允许访问的根及各自允许的访问方式，按名称索引。
        snapshot_ports: 完整父目录历史的读写端口；提供时规划捕获带父目录历史的快照并生成
            第2版计划，否则生成第1版。
        checkpoint: 规划期间反复调用的取消与期限检查；抛出异常即中止规划。
    """

    workspace_root: Path
    sandbox: SandboxBindingV2
    capabilities: ExecutionCapabilityEvidenceV2
    cwd: str = "."
    environment: Mapping[str, str] = field(default_factory=dict)
    secrets: tuple[SecretVersionBinding, ...] = ()
    external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None = None
    snapshot_ports: WorkspaceSnapshotPorts | None = None
    checkpoint: Callable[[], None] | None = None


@dataclass(frozen=True, slots=True)
class ResolvedAction:
    """Resolver对一次调用的解析结果：策略判定用的规范资源，以及规划要观察的Workspace资源。

    Attributes:
        resources: 本次调用声明的规范资源；策略据此判定，计划保存它们及其摘要。
        workspace_resources: 规划时要捕获进Workspace快照的路径与访问方式。
        expected_workspace: 可信准备器事先观察到的完整快照；提供时规划重新捕获的快照必须与它
            相同，否则拒绝规划。
    """

    resources: tuple[CanonicalActionResource, ...]
    workspace_resources: tuple[WorkspaceResourceRequest, ...] = ()
    expected_workspace: WorkspaceSnapshotV2 | None = None


class TrustedActionExecutor(Protocol):
    """Tool的执行端口。Router在计划通过执行前复核并Claim之后调用；执行器不接触审批与Route状态。

    实现约定：

    - 返回`ActionExecutionOutcome`本身（不是子类），`external_action_id`等于计划里的值。
    - 确定没有产生效果时返回`failed`。写效果可能已提交但无法确认时返回`unknown`，或抛出
      `UncertainEffectError`。
    - 其余异常、超时与取消由Router按Tool的效果类别归类：只读记为失败，有副作用记为未知效果。
      因此有副作用的执行器只应在确知没有效果时才返回`failed`。
    - 两个方法都可能在Router的期限到达时被取消。
    """

    async def execute(self, plan: ActionRoutePlan, arguments: BaseModel) -> ActionExecutionOutcome:
        """按冻结的计划执行一次。

        同一计划最多调用一次：Router调用前已把Route原子迁入`running`，此后不会再次Claim执行。

        Args:
            plan: 已通过执行前复核的Route计划。
            arguments: 持久化的调用参数按注册时的输入合同解码出的对象。
        """
        ...

    async def reconcile(
        self, plan: ActionRoutePlan, arguments: BaseModel
    ) -> ActionExecutionOutcome:
        """核对一次结果未知的执行实际产生了什么效果；不重新执行，不重放写效果。

        能确定时返回`succeeded`或`failed`；仍不能确定时返回`unknown`，Router可在尝试上限内再次
        对账；需要人处理时返回`manual_intervention`。
        """
        ...


# 由已解码的参数与规划上下文给出本次调用的资源；只观察，不产生效果。
ResourceResolver = Callable[[BaseModel, ActionPlanningContext], ResolvedAction]
# 注册了显式输入Schema的Tool用它把JSON参数解码为模型对象。
ArgumentDecoder = Callable[[dict[str, JsonValue]], BaseModel]


@dataclass(frozen=True, slots=True)
class TrustedActionDefinition:
    """向Router注册一个Tool所需的全部内容：可信绑定、输入合同、Resolver与执行器。

    由宿主的组合代码构造。Router注册时复核绑定与输入Schema摘要一致；注册之后模型与扩展都无法
    改动注册表。

    Attributes:
        binding: 宿主签发的Tool绑定。
        input_model: 参数的pydantic合同；没有`input_schema`时它的JSON Schema就是输入Schema。
        resolve: 把参数解析为规范资源的Resolver。
        executor: 执行与对账端口。
        input_schema: 显式公布的输入Schema；必须与`decode_arguments`同时提供。
        decode_arguments: 与显式Schema配套的参数解码器。
        agent_prepare: Agent调用在首次规划前的可信异步准备；设置后该Tool只能经Agent入口规划。
        external_roots: 由已持久化的计划重建Workspace之外的根，供执行前复核快照。
    """

    binding: TrustedToolBinding
    input_model: type[BaseModel]
    resolve: ResourceResolver
    executor: TrustedActionExecutor
    input_schema: dict[str, JsonValue] | None = None
    decode_arguments: ArgumentDecoder | None = None
    agent_prepare: AgentActionPreparer | None = None
    external_roots: (
        Callable[[ActionRoutePlan], Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]]]
        | None
    ) = None
    # 写目标是补丁文件：规划与执行前复核的工作区快照用写目标策略（密钥与证书文件可写，ADR 0172）。
    # 只有内置补丁与其回滚设为True。
    patch_targets: bool = False


_ReadCheckpoint = Callable[[], None] | None


def _read_action_snapshot(
    audit: SQLiteActionAuditStore,
    plan_id: UUID,
    checkpoint: _ReadCheckpoint,
    *,
    pure_progress: WorkspacePureProgressFactory | None = None,
) -> ActionRouteSnapshot:
    """有单次控制时显式传递；旧Reader调用不添加参数或替换共享属性。"""
    if pure_progress is not None:
        return audit.load(plan_id, checkpoint=checkpoint, pure_progress=pure_progress)
    if checkpoint is None:
        return audit.load(plan_id)
    return audit.load(plan_id, checkpoint=checkpoint)


# 批准之后Route才可能到达的状态：Route已在其中时，批准早已生效。
_STATES_AFTER_APPROVAL: frozenset[ActionRouteState] = frozenset(
    {
        "ready",
        "running",
        "succeeded",
        "failed",
        "unknown",
        "reconciling",
        "manual_intervention",
    }
)
# 拒绝之后Route的唯一状态。
_STATES_AFTER_REJECTION: frozenset[ActionRouteState] = frozenset({"denied"})


class _ActionReadRouter:
    """原批准、状态与事件的只读转发；不持有计划或执行入口。"""

    _plans: SQLiteExecutionPlanStore
    _audit: SQLiteActionAuditStore

    def approval(self, plan_id: UUID) -> ExecutionApprovalCheckpoint | None:
        """读取Router执行批准检查点；调用方只能据此补齐相同Session投影。"""

        checkpoint = self._plans.load_approval(plan_id)
        return checkpoint.model_copy(deep=True) if checkpoint is not None else None

    def status(
        self,
        plan_id: UUID,
        *,
        checkpoint: _ReadCheckpoint = None,
        pure_progress: WorkspacePureProgressFactory | None = None,
    ) -> ActionRouteSnapshot:
        """读取计划的当前Route投影；读取时核对计划、投影与最后一条审计事件彼此一致。

        Args:
            plan_id: 计划ID。
            checkpoint: 读取期间调用的取消与期限检查。
            pure_progress: 解码父目录历史等纯计算阶段使用的进度检查点工厂。

        Raises:
            KernelError: `action_route_not_found`计划不存在；`action_audit_store_corrupt`审计记录
                损坏或彼此不一致。
        """
        if pure_progress is None:
            return _read_action_snapshot(self._audit, plan_id, checkpoint)
        return _read_action_snapshot(self._audit, plan_id, checkpoint, pure_progress=pure_progress)

    def events(self, plan_id: UUID) -> tuple[ActionAuditEvent, ...]:
        """按序返回计划的全部审计事件，并核对哈希链完整且与当前投影一致。

        Raises:
            KernelError: `action_route_not_found`；`action_audit_store_corrupt`事件链损坏或不完整。
        """
        return self._audit.events(plan_id)


class TrustedActionRouter(_ActionReadRouter):
    """Trusted Action的唯一入口：规划、审批、执行、对账与中断恢复都经这里推进Route。

    分工：Router持有Tool注册表与策略；Execution Plan库（`plans`）保存计划与批准检查点；
    审计库（`audit`）保存Route状态、Operation与审计事件。批准的权威记录是Execution Plan库里的
    批准检查点：策略要求审批的计划，执行前必须读到与计划指纹匹配的批准；Session里的审批内容
    只是它的投影。

    Router不拥有也不关闭这两个Store；注册表只在宿主组合阶段写入。并发调用由Store的SQLite事务与
    状态CAS裁决：同一计划只有一个调用方能Claim执行。
    """

    def __init__(
        self,
        *,
        plans: SQLiteExecutionPlanStore,
        audit: SQLiteActionAuditStore,
        workspace_root: Callable[[str], Path],
        policy: DefaultCodingRiskPolicy | None = None,
        execute_timeout_seconds: float = 300.0,
        reconcile_timeout_seconds: float = 30.0,
        max_reconciliation_attempts: int = 3,
        snapshot_ports: WorkspaceSnapshotPorts | None = None,
    ) -> None:
        """组合Router；不打开也不迁移任何Store。

        Args:
            plans: Execution Plan与批准检查点的Store。
            audit: Route状态、Operation与审计事件的Store。
            workspace_root: 由Workspace ID解析当前根目录，执行前复核快照时使用。
            policy: 风险策略，缺省为`DefaultCodingRiskPolicy`。
            execute_timeout_seconds: 一次执行的期限（秒），不超过86400。
            reconcile_timeout_seconds: 一次对账的期限（秒），不超过3600。
            max_reconciliation_attempts: 同一计划的对账尝试上限（1～128），用尽后转人工处置。
            snapshot_ports: 完整父目录历史的读写端口；执行前复核第2版计划的快照时需要。

        Raises:
            KernelError: `action_route_limits_invalid`，期限或尝试上限超出范围。
        """
        if (
            not 0 < execute_timeout_seconds <= 86400
            or not 0 < reconcile_timeout_seconds <= 3600
            or not 1 <= max_reconciliation_attempts <= 128
        ):
            raise KernelError("action_route_limits_invalid", "Action Route期限或尝试上限无效")
        self._snapshot_ports = snapshot_ports
        self._plans = plans
        self._audit = audit
        self._workspace_root = workspace_root
        self._policy = policy or DefaultCodingRiskPolicy()
        self._execute_timeout_seconds = execute_timeout_seconds
        self._reconcile_timeout_seconds = reconcile_timeout_seconds
        self._max_reconciliation_attempts = max_reconciliation_attempts
        self._definitions: dict[tuple[str, str, str], TrustedActionDefinition] = {}

    def register(self, definition: TrustedActionDefinition) -> None:
        """注册一个Tool定义；等价于只含一项的`register_many`。"""
        self.register_many((definition,))

    def register_many(self, definitions: Sequence[TrustedActionDefinition]) -> None:
        """先验证全部定义与冲突，再一次发布注册表，避免目录安装留下部分集合。

        Raises:
            KernelError: `trusted_tool_duplicate`同一(source, source_id, tool)重复；
                `trusted_tool_decoder_invalid`显式Schema与解码器没有成对提供；
                `trusted_tool_schema_invalid`显式Schema不是规范JSON对象；
                `trusted_tool_schema_mismatch`输入Schema的摘要与绑定声明的不同。
                任一失败时注册表保持原样。
        """

        checked = tuple(_validated_definition(item) for item in definitions)
        keys = [
            (item.binding.source, item.binding.source_id, item.binding.tool) for item in checked
        ]
        if len(keys) != len(set(keys)) or any(key in self._definitions for key in keys):
            raise KernelError("trusted_tool_duplicate", "Trusted Tool重复注册")
        updated = dict(self._definitions)
        updated.update(zip(keys, checked, strict=True))
        self._definitions = updated

    def bindings(
        self, *, source: str | None = None, source_id: str | None = None
    ) -> tuple[TrustedToolBinding, ...]:
        """返回已注册Tool绑定的副本，可按来源种类与来源ID过滤；按(source, source_id, tool)排序。"""
        selected = (
            definition.binding.model_copy(deep=True)
            for definition in self._definitions.values()
            if (source is None or definition.binding.source == source)
            and (source_id is None or definition.binding.source_id == source_id)
        )
        return tuple(sorted(selected, key=lambda item: (item.source, item.source_id, item.tool)))

    def plan(
        self, invocation: CodingActionInvocation, context: ActionPlanningContext
    ) -> ActionRouteSnapshot:
        """把一次调用冻结为Route计划并持久化；同一`invocation_id`重复规划返回原计划。

        规划时冻结：Tool绑定、规范化后的参数、Resolver声明的资源、Workspace快照、环境与Secret版本、
        Sandbox、能力证据，以及策略决定。初始状态由策略决定给出：拒绝为`denied`，需要审批为
        `pending_approval`，放行为`ready`。本方法不执行任何效果。

        Args:
            invocation: 调用请求。
            context: 宿主提供的执行环境。

        Returns:
            新建或已存在的Route投影。

        Raises:
            KernelError: `trusted_tool_not_registered`Tool未注册；
                `trusted_tool_contract_changed`调用携带的版本或指纹与注册的不同；
                `raw_secret_rejected`参数里有疑似明文凭据的字段名；
                `tool_invalid_arguments`参数不符合输入合同；
                `idempotency_key_required`非幂等写或破坏性Tool没有幂等键；
                `action_preparation_required`该Tool只能经Agent入口规划；
                `action_invocation_conflict`同一调用ID已绑定另一份计划。
                Resolver、解码器与策略抛出的异常按固定码表归一，未登记的一律是
                `action_plan_failed`。
        """
        checked = CodingActionInvocation.model_validate_json(invocation.model_dump_json())
        definition = self._definition(checked.source, checked.source_id, checked.tool)
        return plan_action(
            checked,
            context,
            definition,
            policy=self._policy,
            plans=self._plans,
            audit=self._audit,
        )

    def decide(
        self,
        plan_id: UUID,
        decision: ApprovalDecision,
        *,
        decided_at: datetime | None = None,
    ) -> ActionRouteSnapshot:
        """记录对一份待审批计划的决定，并把Route推进到`ready`或`denied`。

        先在Execution Plan库写入绑定计划指纹的批准检查点，再迁移Route；两步之间崩溃时，以同一决定
        再次调用会补完迁移。同一计划只接受一个决定：重复提交相同的结果、审批人与原因返回当前
        Route，不产生新事件；不同的决定被拒绝。

        Args:
            plan_id: 计划ID。
            decision: 审批结果、审批人与原因。
            decided_at: 决定时间，缺省取当前时间；该计划已有决定时，给出的时间必须与记录相同。

        Returns:
            决定生效后的Route投影。

        Raises:
            KernelError: `action_route_not_found`；
                `action_approval_not_required`计划的策略决定不是需要审批；
                `approval_conflict`该计划已记录了不同的决定；
                `action_route_conflict`Route当前状态与该决定不相容。
        """

        checked_decision = ApprovalDecision.model_validate_json(decision.model_dump_json())
        current = self._audit.load(plan_id)
        if current.plan.execution.policy.decision is not PolicyDecisionKind.REQUIRE_APPROVAL:
            raise KernelError("action_approval_not_required", "Action计划不接受人工审批")
        checkpoint = self._record_approval_checkpoint(
            plan_id, current, checked_decision, decided_at
        )
        target: ActionRouteState = (
            "ready" if checked_decision.outcome is ApprovalOutcome.APPROVED else "denied"
        )
        # Route已经处于这个决定之后才可能到达的状态：决定早已生效，重复提交不产生新事件。
        already_applied = _STATES_AFTER_APPROVAL if target == "ready" else _STATES_AFTER_REJECTION
        if current.state in already_applied:
            return current
        if current.state != "pending_approval":
            raise KernelError("action_route_conflict", "Action审批与当前Route状态冲突")
        return self._audit.transition(
            plan_id,
            expected={"pending_approval"},
            target=target,
            approval_outcome=checked_decision.outcome,
            approval_actor=checked_decision.actor,
            error_code=("approval_rejected" if target == "denied" else None),
            occurred_at=checkpoint.decision.decided_at,
        )

    def _record_approval_checkpoint(
        self,
        plan_id: UUID,
        current: ActionRouteSnapshot,
        decision: ApprovalDecision,
        decided_at: datetime | None,
    ) -> ExecutionApprovalCheckpoint:
        """返回这份计划的批准检查点：已有检查点时核对它记录的是同一决定，否则写入新的检查点。

        新检查点绑定计划的Execution指纹，时间取`decided_at`，未给出时取当前时间。检查点写在
        Route迁移之前：两步之间崩溃时，以同一决定再次调用`decide`会补完迁移。

        Raises:
            KernelError: `approval_conflict`，已有检查点的结果、审批人或原因与`decision`不同，
                或给出的`decided_at`与记录的时间不同。
        """
        existing = self._plans.load_approval(plan_id)
        if existing is not None:
            recorded = existing.decision
            if (recorded.outcome, recorded.actor, recorded.reason) != (
                decision.outcome,
                decision.actor,
                decision.reason,
            ) or (decided_at is not None and recorded.decided_at != decided_at):
                raise KernelError("approval_conflict", "Action计划已经绑定其他审批决定")
            return existing
        checkpoint = ExecutionApprovalCheckpoint(
            plan_id=plan_id,
            plan_fingerprint=current.plan.execution.fingerprint,
            decision=ApprovalRecord(
                outcome=decision.outcome,
                actor=decision.actor,
                reason=decision.reason,
                request_fingerprint=current.plan.execution.fingerprint,
                decided_at=decided_at or utc_now(),
            ),
        )
        self._plans.record_approval(checkpoint)
        return checkpoint

    async def execute(self, plan_id: UUID) -> ActionExecutionOutcome:
        """执行一份已批准（或策略放行）的计划一次，返回执行器的结论。

        执行前复核：两个Store里的计划一致、注册表里的绑定未变、Workspace仍与规划时的快照相同、
        批准有效。通过后Claim把Route原子迁入`running`并写下带期限的Operation，再调用执行器；
        结论与Route的新状态在同一事务里提交。

        结果不确定（超时、取消、执行器异常、返回值不合合同）时按Tool的效果类别归类：只读记为
        `failed`；有副作用记为`unknown`——效果可能已经发生，本方法不重试，之后只能`reconcile`。
        批准后Workspace已变化的计划以`failed`（`execution_plan_stale`）结束，执行器没有被调用。

        Returns:
            已归一公开失败码的结论；其`kind`就是Route的新状态。

        Raises:
            KernelError: 执行前复核不通过，Route状态不变：`action_route_not_found`、
                `action_plan_mismatch`、`trusted_tool_contract_changed`、`action_not_approved`等；
                Route不在`ready`时是`action_route_conflict`。
            asyncio.CancelledError: 调用被取消；结论提交之后重新抛出。
        """

        return await execute_action(self, plan_id)

    async def reconcile(self, plan_id: UUID) -> ActionExecutionOutcome:
        """对一份处于`unknown`的计划做一次对账，返回对账结论。

        只调用执行器的`reconcile`，不调用`execute`，不重放写效果。Claim把Route迁入`reconciling`
        并写下带期限的Operation；结论是`succeeded`、`failed`或`manual_intervention`时Route进入
        对应终态，仍不能确定（含超时、取消、执行器异常）时回到`unknown`，可在尝试上限内再次对账。
        不支持对账的Tool（`recovery_mode`为`none`）与尝试已用尽的计划直接转`manual_intervention`。

        Raises:
            KernelError: `action_route_not_found`；`trusted_tool_not_registered`或
                `trusted_tool_contract_changed`注册表里已没有计划冻结的绑定；
                `action_route_conflict`Route不在`unknown`；
                `action_audit_store_corrupt`持久化的参数无法再解码。
            asyncio.CancelledError: 调用被取消；Route回到`unknown`之后重新抛出。
        """

        return await reconcile_action(self, plan_id)

    def recover_interrupted(self) -> tuple[UUID, ...]:
        """把全部遗留执行态收敛为UNKNOWN，不调用Executor。

        Returns:
            本次由`running`或`reconciling`收敛为`unknown`的计划ID。
        """

        return recover_interrupted_actions(self)

    def recover_interrupted_plan(self, plan_id: UUID) -> ActionRouteSnapshot:
        """把单个遗留执行态收敛为UNKNOWN，不调用Executor；不在执行中的计划原样返回。"""

        return recover_interrupted_action(self, plan_id)

    def extension_port(
        self,
        *,
        source: str,
        source_id: str,
        context: Callable[[], ActionPlanningContext],
    ) -> ExtensionActionPort:
        """为一个扩展来源签发受限端口：只能规划、执行、对账和读取该来源自己的计划。

        Args:
            source: 扩展来源种类，`mcp`、`skill`、`hook`或`custom`；不能是`builtin`。
            source_id: 该来源的稳定ID。
            context: 每次规划时调用，返回当时的规划上下文。

        Raises:
            KernelError: `extension_source_invalid`，来源种类不是扩展。
        """
        if source not in {"mcp", "skill", "hook", "custom"}:
            raise KernelError("extension_source_invalid", "扩展端口来源类型无效")
        return ExtensionActionPort(self, source=source, source_id=source_id, context=context)

    def _prepare_execution(
        self, plan_id: UUID
    ) -> tuple[ActionRouteSnapshot, TrustedActionDefinition, BaseModel]:
        """执行前复核，全部通过才允许Claim；任何一项失败都不改变Route状态。

        依次核对：审计库与Execution Plan库里的计划相同；注册表里的绑定与计划冻结的相同；
        Workspace（及由受信定义重建的外部根）仍与规划时的快照相同；批准检查点对该计划有效。
        最后用注册的解码器还原持久化的参数。
        """
        current = self._audit.load(plan_id)
        plan = current.plan
        persisted = self._plans.load_plan(plan_id)
        if persisted != plan.execution:
            raise KernelError("action_plan_mismatch", "Action Route与Execution Plan不一致")
        definition = self._matching_definition(plan)
        # 外部根只能由已匹配的受信定义重建；模型参数不能直接指定宿主路径。
        external = None if definition.external_roots is None else definition.external_roots(plan)
        verify_host_workspace_snapshot(
            plan.execution.workspace,
            self._workspace_root,
            self._snapshot_ports,
            external_roots=external,
            patch_targets=definition.patch_targets,
        )
        approval = self._plans.load_approval(plan_id)
        if not execution_is_approved(plan.execution, approval):
            raise KernelError("action_not_approved", "Action Execution Plan尚未获得有效批准")
        arguments = decode_persisted_action_arguments(definition, plan.invocation)
        return current, definition, arguments

    def _matching_definition(self, plan: ActionRoutePlan) -> TrustedActionDefinition:
        """取计划对应的注册定义，并要求其绑定与计划冻结的完全相同。"""
        definition = self._definition(
            plan.binding.source, plan.binding.source_id, plan.binding.tool
        )
        if definition.binding != plan.binding:
            raise KernelError("trusted_tool_contract_changed", "执行前Trusted Tool绑定已经变化")
        return definition

    def _definition(self, source: str, source_id: str, tool: str) -> TrustedActionDefinition:
        try:
            return self._definitions[(source, source_id, tool)]
        except KeyError:
            raise KernelError(
                "trusted_tool_not_registered", "Tool未通过Trusted Action入口注册"
            ) from None

    @staticmethod
    def _validate_outcome_identity(plan: ActionRoutePlan, outcome: ActionExecutionOutcome) -> None:
        """要求执行器返回的`external_action_id`等于计划里的值。"""
        if outcome.external_action_id != plan.external_action_id:
            raise KernelError("external_action_identity_mismatch", "外部Action身份与计划不一致")


class ExtensionActionPort:
    """扩展只持有此能力端口，不获得executor、Session、Secret或文件系统对象。

    端口固定了来源种类与来源ID，只能触及该来源自己的计划；它没有审批入口，扩展不能批准计划。
    由`TrustedActionRouter.extension_port`签发。
    """

    __slots__ = ("__context", "__router", "__source", "__source_id")

    def __init__(
        self,
        router: TrustedActionRouter,
        *,
        source: str,
        source_id: str,
        context: Callable[[], ActionPlanningContext],
    ) -> None:
        self.__router = router
        self.__source = source
        self.__source_id = source_id
        self.__context = context

    def bindings(self) -> tuple[TrustedToolBinding, ...]:
        """返回本来源已注册的Tool绑定。"""
        return self.__router.bindings(source=self.__source, source_id=self.__source_id)

    def plan(
        self,
        *,
        invocation_id: UUID,
        tool: str,
        tool_version: str,
        tool_fingerprint: str,
        arguments: dict[str, JsonValue],
        idempotency_key: str | None = None,
    ) -> ActionRouteSnapshot:
        """以本来源的身份规划一次调用；来源种类与来源ID由端口固定，调用方不能指定。

        规划上下文取自签发端口时给定的工厂；其余语义与`TrustedActionRouter.plan`相同。
        """
        invocation = CodingActionInvocation(
            invocation_id=invocation_id,
            source=cast(ToolSourceKind, self.__source),
            source_id=self.__source_id,
            tool=tool,
            tool_version=tool_version,
            tool_fingerprint=tool_fingerprint,
            arguments=arguments,
            idempotency_key=idempotency_key,
        )
        return self.__router.plan(invocation, self.__context())

    async def execute(self, plan_id: UUID) -> ActionExecutionOutcome:
        """执行本来源的一份计划，语义同`TrustedActionRouter.execute`。

        Raises:
            KernelError: `extension_plan_denied`，计划属于其他来源。
        """
        current = self.__router.status(plan_id)
        if (
            current.plan.binding.source != self.__source
            or current.plan.binding.source_id != self.__source_id
        ):
            raise KernelError("extension_plan_denied", "扩展不能使用其他来源的Action计划")
        return await self.__router.execute(plan_id)

    async def reconcile(self, plan_id: UUID) -> ActionExecutionOutcome:
        """对账本来源的一份计划，语义同`TrustedActionRouter.reconcile`。

        Raises:
            KernelError: `extension_plan_denied`，计划属于其他来源。
        """
        current = self.__router.status(plan_id)
        if (
            current.plan.binding.source != self.__source
            or current.plan.binding.source_id != self.__source_id
        ):
            raise KernelError("extension_plan_denied", "扩展不能核对其他来源的Action计划")
        return await self.__router.reconcile(plan_id)

    def status(self, plan_id: UUID) -> ActionRouteSnapshot:
        """读取本来源一份计划的Route投影。

        Raises:
            KernelError: `extension_plan_denied`，计划属于其他来源。
        """
        current = self.__router.status(plan_id)
        if (
            current.plan.binding.source != self.__source
            or current.plan.binding.source_id != self.__source_id
        ):
            raise KernelError("extension_plan_denied", "扩展不能读取其他来源的Action计划")
        return current


def _validated_definition(definition: TrustedActionDefinition) -> TrustedActionDefinition:
    """注册前复核一份定义并返回规范化的副本。

    要求：绑定能重新通过合同校验；显式Schema与解码器成对出现；输入Schema的摘要等于绑定声明的
    `input_schema_sha256`。
    """
    binding = TrustedToolBinding.model_validate_json(definition.binding.model_dump_json())
    if (definition.input_schema is None) != (definition.decode_arguments is None):
        raise KernelError(
            "trusted_tool_decoder_invalid",
            "显式Trusted Tool Schema必须同时提供参数解码器",
        )
    schema = (
        definition.input_model.model_json_schema()
        if definition.input_schema is None
        else canonical_json_object(definition.input_schema)
    )
    schema_digest = canonical_digest(schema)
    if schema_digest != binding.input_schema_sha256:
        raise KernelError("trusted_tool_schema_mismatch", "Trusted Tool输入Schema摘要不匹配")
    return TrustedActionDefinition(
        binding=binding,
        input_model=definition.input_model,
        resolve=definition.resolve,
        executor=definition.executor,
        input_schema=schema if definition.input_schema is not None else None,
        decode_arguments=definition.decode_arguments,
        agent_prepare=definition.agent_prepare,
        external_roots=definition.external_roots,
        patch_targets=definition.patch_targets,
    )
