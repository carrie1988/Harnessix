"""Trusted Action规划：规范化调用、解析资源、判定策略、捕获Workspace快照，冻结为Route计划。

规划是一次调用进入Router的第一步，也是唯一决定“批准的是什么”的地方：Tool绑定、规范化后的参数、
资源、Workspace快照、环境与Secret版本、Sandbox、能力证据和策略决定都在这里写进不可变的计划。
规划不产生效果；重复规划同一调用ID只返回原计划。

计划先写审计库，再写Execution Plan库。审计库持有完整计划：两次写入之间崩溃时，下一次规划同一
调用会把Execution Plan补写回去。

本模块不负责：审批与执行（`router.py`、`operation_router.py`），Agent调用的异步准备
（`agent_preplanning.py`）。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, cast
from uuid import UUID, uuid5

from pydantic import BaseModel, JsonValue, ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, PolicyDecisionKind
from harnessix.execution.contracts import (
    ExecutionIntent,
    ExecutionPlanV2,
    ExecutionPolicyBinding,
    canonical_digest,
)
from harnessix.execution.planner import build_execution_plan_v2, build_execution_plan_v3
from harnessix.execution.store import SQLiteExecutionPlanStore
from harnessix.tools.argument_feedback import invalid_argument_message
from harnessix.tools.workspace import ReadOperation
from harnessix.trusted_actions.contracts import (
    ActionRoutePlan,
    ActionRouteSnapshot,
    ActionRouteState,
    CanonicalActionResource,
    CodingActionInvocation,
    TrustedToolBinding,
    action_route_plan_fingerprint,
)
from harnessix.trusted_actions.policy import DefaultCodingRiskPolicy
from harnessix.trusted_actions.public_errors import sanitize_plan_exception
from harnessix.trusted_actions.store import SQLiteActionAuditStore
from harnessix.trusted_actions.versioned_contracts import ActionRoutePlanV2
from harnessix.workspace.contracts import WorkspaceSnapshot
from harnessix.workspace.native_observation_io import NativeReadOperation, UpstreamCheckpointError
from harnessix.workspace.snapshot import capture_workspace_snapshot
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2
from harnessix.workspace.snapshot_v2 import capture_workspace_snapshot_v2

if TYPE_CHECKING:
    from harnessix.trusted_actions.router import (
        ActionPlanningContext,
        ResolvedAction,
        TrustedActionDefinition,
    )

# 导出external_action_id的UUIDv5命名空间。
_EXTERNAL_ACTION_NAMESPACE = UUID("03e94e61-ab1c-4af5-b3da-46bf017b07b2")
# 参数字段名归一后等于这些词或以“_词”结尾，即视为明文凭据并拒绝规划：调用参数会随计划持久化，
# 凭据只能经Secret绑定注入。
_SENSITIVE_KEYS = frozenset(
    {
        "access_key",
        "api_key",
        "apikey",
        "authorization",
        "credential",
        "password",
        "private_key",
        "secret",
        "secret_key",
        "token",
    }
)


def plan_action(
    invocation: CodingActionInvocation,
    context: ActionPlanningContext,
    definition: TrustedActionDefinition,
    *,
    policy: DefaultCodingRiskPolicy,
    plans: SQLiteExecutionPlanStore,
    audit: SQLiteActionAuditStore,
    prepared: ResolvedAction | None = None,
) -> ActionRouteSnapshot:
    """把一次调用规划为Route并写入两个Store；`TrustedActionRouter.plan`的实现。

    同一`invocation_id`已有计划时不重新规划：调用与绑定完全相同则返回原Route，并把Execution Plan
    补写进`plans`（修复上次在两个Store之间崩溃留下的缺口）；不同则拒绝。

    Args:
        invocation: 调用请求。
        context: 宿主提供的执行环境。
        definition: 该Tool的注册定义。
        policy: 风险策略。
        plans: Execution Plan库。
        audit: 审计库。
        prepared: 可信准备器已给出的解析结果；提供时不再调用Resolver。None表示由本函数调用
            Resolver；定义设置了`agent_prepare`时必须提供。

    Returns:
        新建或已存在的Route投影；初始状态见`_INITIAL_STATE_BY_DECISION`。

    Raises:
        KernelError: 见`TrustedActionRouter.plan`。
    """

    checked, arguments = _normalize_invocation(invocation, definition)
    return _plan_normalized_action(
        checked,
        arguments,
        context,
        definition,
        policy=policy,
        plans=plans,
        audit=audit,
        prepared=prepared,
    )


def _plan_normalized_action(
    checked: CodingActionInvocation,
    arguments: BaseModel,
    context: ActionPlanningContext,
    definition: TrustedActionDefinition,
    *,
    policy: DefaultCodingRiskPolicy,
    plans: SQLiteExecutionPlanStore,
    audit: SQLiteActionAuditStore,
    prepared: ResolvedAction | None = None,
) -> ActionRouteSnapshot:
    """对已规范化的调用执行规划算法；Agent异步准备之后也走这里，不再调用参数解码器。

    流程：
    1. 该调用ID已有Route时：调用与绑定相同则把Execution Plan补写进`plans`并返回原Route，
       不同则以`action_invocation_conflict`拒绝；
    2. 定义要求可信准备而没有`prepared`时以`action_preparation_required`拒绝；
       非幂等写或破坏性Tool没有幂等键时以`idempotency_key_required`拒绝；
    3. 调用Resolver（或采用`prepared`），异常按`resolve`阶段码表归一；
    4. 重新校验、排序并去重资源；
    5. 调用策略判定，异常按`policy`阶段归一为`action_plan_failed`；
    6. 捕获Workspace快照；`prepared`带预期快照而重新捕获的不同时以
       `action_preparation_workspace_changed`拒绝；
    7. 组装Route计划，先写审计库（按策略决定得到初始状态），再写Execution Plan库。
    第1～6步失败时两个Store都不写；第7步两次写入之间崩溃时，下次规划同一调用会在第1步补写。

    Args:
        checked: 参数已规范化的调用。
        arguments: 由规范参数解码出的参数对象，交给Resolver。
        context: 宿主提供的执行环境。
        definition: 该Tool的注册定义。
        policy: 风险策略。
        plans: Execution Plan库。
        audit: 审计库。
        prepared: 可信准备器给出的解析结果；None表示调用`definition.resolve`。

    Returns:
        新建或已存在的Route投影。

    Raises:
        KernelError: 上述流程中列出的错误码；Resolver异常按码表归一（未登记的为
            `action_plan_failed`）；资源无效`action_resource_invalid`、重复`action_resource_duplicate`；
            快照捕获与Store写入的错误原样抛出。
    """
    binding = definition.binding
    # 1. 幂等：同一调用ID只对应一份计划。
    existing = _load_existing_route(audit, checked, binding)
    if existing is not None:
        # Audit持有完整Execution Plan，可修复首次规划在第二个Store写入前中断的窗口。
        plans.save_plan(existing.plan.execution)
        return existing
    # 2. 入口与幂等键前提。
    if definition.agent_prepare is not None and prepared is None:
        raise KernelError("action_preparation_required", "该Action必须经Agent可信准备入口规划")
    if (
        binding.effect_class in {EffectClass.NON_IDEMPOTENT_WRITE, EffectClass.DESTRUCTIVE}
        and checked.idempotency_key is None
    ):
        raise KernelError("idempotency_key_required", "该Action必须携带幂等键")
    # 3～5. 解析资源并判定策略；回调异常只以固定码表公开。
    try:
        resolved = prepared if prepared is not None else definition.resolve(arguments, context)
    except Exception as error:
        raise sanitize_plan_exception(error, stage="resolve") from None
    resources = _canonical_resources(resolved.resources)
    try:
        decision = policy.evaluate(binding, resources, context.sandbox, context.secrets)
    except Exception as error:
        raise sanitize_plan_exception(error, stage="policy") from None
    # 6. 冻结Workspace事实；可信准备时观察到的快照必须仍然成立。
    workspace = _capture_planned_workspace(context, resolved, definition)
    if resolved.expected_workspace is not None and workspace != resolved.expected_workspace:
        raise KernelError(
            "action_preparation_workspace_changed", "可信准备后Workspace完整观察已变化"
        )
    # 7. 组装并持久化：先审计库（完整计划），再Execution Plan库。
    route = _build_route(checked, binding, resources, context, decision, workspace)
    snapshot = audit.save_plan(route, initial_state=_INITIAL_STATE_BY_DECISION[decision.decision])
    plans.save_plan(route.execution)
    return snapshot


# 策略决定到Route初始状态的映射：`DENY`→`denied`（终态），`REQUIRE_APPROVAL`→`pending_approval`
# （等待审批），`ALLOW`→`ready`（可以直接执行）。
_INITIAL_STATE_BY_DECISION: dict[PolicyDecisionKind, ActionRouteState] = {
    PolicyDecisionKind.DENY: "denied",
    PolicyDecisionKind.REQUIRE_APPROVAL: "pending_approval",
    PolicyDecisionKind.ALLOW: "ready",
}


def _capture_planned_workspace(
    context: ActionPlanningContext, resolved: ResolvedAction, definition: TrustedActionDefinition
) -> WorkspaceSnapshot | WorkspaceSnapshotV2:
    """按解析出的Workspace资源捕获快照。

    宿主提供了父目录历史的读写端口（`snapshot_ports`）时捕获带父目录历史的第2版快照，
    否则捕获第1版。`definition.patch_targets`为True时按写目标策略观察（ADR 0172）。

    Args:
        context: 规划上下文，提供Workspace根、cwd、外部根、平台与快照端口。
        resolved: Resolver的解析结果，提供要捕获的Workspace资源。
        definition: 该Tool的注册定义。

    Returns:
        第1版或第2版Workspace快照。

    Raises:
        KernelError: 快照捕获失败时由捕获函数抛出，例如路径被拒绝。
    """
    if context.snapshot_ports is None:
        return capture_workspace_snapshot(
            context.workspace_root,
            cwd=context.cwd,
            resources=resolved.workspace_resources,
            external_roots=context.external_roots,
            platform=context.capabilities.platform,
            patch_targets=definition.patch_targets,
        )
    return capture_workspace_snapshot_v2(
        context.workspace_root,
        cwd=context.cwd,
        resources=resolved.workspace_resources,
        external_roots=context.external_roots,
        platform=context.capabilities.platform,
        checkpoint=_planning_checkpoint(context),
        write_blob=context.snapshot_ports.write_blob,
        read_blob=context.snapshot_ports.read_blob,
        patch_targets=definition.patch_targets,
    )


def _planning_checkpoint(context: ActionPlanningContext) -> Callable[[], None]:
    """构造本次快照捕获使用的检查点：整次规划共用一个读取期限，不按每个父目录重置。

    Args:
        context: 规划上下文；`checkpoint`为None时只有读取期限检查，否则同时运行上游Turn的
            取消与期限检查。

    Returns:
        无参检查函数；超过读取期限或上游取消时抛出异常。上游异常被解包后原样抛出，
        不会被当作快照错误。
    """
    if context.checkpoint is None:
        return ReadOperation().checkpoint
    operation = NativeReadOperation(context.checkpoint)

    def check() -> None:
        """运行读取期限与上游检查；上游异常解包后原样抛出。

        Raises:
            BaseException: 上游检查抛出的原异常，或读取期限到达时的错误。
        """
        try:
            operation.checkpoint()
        except UpstreamCheckpointError as error:
            raise error.error from None

    return check


def canonical_json_object(value: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """复制并规范化JSON对象，拒绝非有限数字、递归值和非对象结果。

    规范化是一次键排序的JSON往返：结果与输入不共享任何可变对象，元组变为列表。

    Args:
        value: 待复制的JSON对象，例如显式输入Schema或调用参数。

    Returns:
        新的JSON对象副本。

    Raises:
        KernelError: `trusted_tool_schema_invalid`，含不能编码的值、NaN或无穷大、递归过深，
            或结果不是JSON对象。
    """

    try:
        decoded = json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        raise KernelError(
            "trusted_tool_schema_invalid", "Trusted Tool Schema不是规范JSON"
        ) from None
    if type(decoded) is not dict:
        raise KernelError("trusted_tool_schema_invalid", "Trusted Tool Schema必须是JSON对象")
    return cast(dict[str, JsonValue], decoded)


def decode_action_arguments(
    definition: TrustedActionDefinition,
    arguments: Mapping[str, JsonValue],
) -> BaseModel:
    """按注册时冻结的Pydantic合同或显式解码器解析参数。

    Args:
        definition: 该Tool的注册定义；有`decode_arguments`时用它，否则用`input_model`。
        arguments: JSON参数对象。

    Returns:
        解码出的参数对象。

    Raises:
        KernelError: `trusted_tool_schema_invalid`参数不是规范JSON对象；解码器抛出的`KernelError`。
        TypeError: 显式解码器返回的不是`BaseModel`。
        ValidationError: 参数不符合`input_model`。
    """

    if definition.decode_arguments is None:
        return decode_model_input(definition.input_model, arguments)
    decoded = definition.decode_arguments(canonical_json_object(arguments))
    if not isinstance(decoded, BaseModel):
        raise TypeError("Trusted Tool参数解码器必须返回BaseModel")
    return decoded


def decode_model_input(
    input_model: type[BaseModel], arguments: Mapping[str, JsonValue]
) -> BaseModel:
    """按Pydantic输入模型解析参数：先复制为规范JSON对象，再以JSON模式校验。

    Args:
        input_model: 输入模型。
        arguments: JSON参数对象。

    Returns:
        解码出的参数对象。

    Raises:
        KernelError: `trusted_tool_schema_invalid`参数不是规范JSON对象。
        ValidationError: 参数不符合`input_model`。
    """
    copied = canonical_json_object(arguments)
    return input_model.model_validate_json(json.dumps(copied, ensure_ascii=False, allow_nan=False))


def decode_model_arguments(
    arguments: Mapping[str, JsonValue],
    decode: Callable[[Mapping[str, JsonValue]], BaseModel],
    schema: Callable[[], Mapping[str, JsonValue]],
) -> tuple[BaseModel, dict[str, JsonValue]]:
    """按规划的同一规则检查并解码模型给出的参数，导出规范JSON形式。

    Trusted Action规划（`_normalize_invocation`）与不经Router的Skill直接层工具（ADR 0210）共用，
    两处给模型的拒绝码与说明因此逐字相同。

    流程：
    1. 参数字段名疑似明文凭据时以`raw_secret_rejected`拒绝（只看字段名，不看值）；
    2. 解码并导出规范JSON；`ValidationError`、`ValueError`、`TypeError`以`tool_invalid_arguments`
       拒绝，消息只列出Schema的字段要求，不含参数值；其余异常按`decode`阶段码表归一。

    Args:
        arguments: 模型给出的JSON参数对象。
        decode: 解码函数，返回解码出的参数对象。
        schema: 返回输入JSON Schema的函数；只在参数不合合同时调用，用来写说明。

    Returns:
        (解码出的参数对象, 规范JSON形式的参数)。

    Raises:
        KernelError: 上述流程中列出的错误码，或`decode`阶段码表允许公开的解码器错误码，
            未登记的为`action_plan_failed`。
    """
    if _find_sensitive_path(arguments) is not None:
        raise KernelError("raw_secret_rejected", "Action参数包含疑似明文凭据字段")
    try:
        decoded = decode(arguments)
        dumped = decoded.model_dump(mode="json")
        if type(dumped) is not dict:
            raise ValueError
        normalized = cast(dict[str, JsonValue], dumped)
    except (ValidationError, ValueError, TypeError) as error:
        raise KernelError(
            "tool_invalid_arguments",
            invalid_argument_message(
                schema(),
                arguments,
                trusted_action=True,
                validation_errors=(
                    error.errors(include_url=False, include_input=False, include_context=False)
                    if isinstance(error, ValidationError)
                    else ()
                ),
            ),
        ) from None
    except Exception as error:
        # 显式Decoder同样是回调边界，不能凭KernelError类型公开内部正文。
        raise sanitize_plan_exception(error, stage="decode") from None
    return decoded, normalized


def decode_persisted_action_arguments(
    definition: TrustedActionDefinition, invocation: CodingActionInvocation
) -> BaseModel:
    """用注册的解码器还原计划里持久化的参数；执行前复核时调用。

    规划时同样的参数已经解码成功，所以此处任何解码失败都说明持久记录或注册合同已不一致，
    一律归为审计记录损坏。

    Args:
        definition: 与计划绑定相同的注册定义。
        invocation: 计划里冻结的规范化调用。

    Returns:
        解码出的参数对象，交给执行器。

    Raises:
        KernelError: `action_audit_store_corrupt`，参数不再能解码。
    """
    try:
        return decode_action_arguments(definition, invocation.arguments)
    except (KernelError, ValidationError, ValueError, TypeError):
        raise KernelError("action_audit_store_corrupt", "持久Action参数不再可解析") from None


def _normalize_invocation(
    invocation: CodingActionInvocation,
    definition: TrustedActionDefinition,
) -> tuple[CodingActionInvocation, BaseModel]:
    """核对调用携带的Tool版本与指纹，拒绝疑似明文凭据，并把参数换成规范形式。

    参数先按输入合同解码，再导出为JSON写回调用：缺省字段被补齐，冻结进计划的是这一规范形式。

    流程：
    1. 调用携带的版本或指纹与注册绑定不同时以`trusted_tool_contract_changed`拒绝；
    2. 按`decode_model_arguments`拒绝疑似明文凭据字段、解码并导出规范JSON；Schema取注册定义的
       `input_schema`，没有时取`input_model`生成的Schema。

    Args:
        invocation: 已通过合同校验的调用。
        definition: 该Tool的注册定义。

    Returns:
        (参数已换成规范形式的调用副本, 解码出的参数对象)。

    Raises:
        KernelError: `trusted_tool_contract_changed`，以及`decode_model_arguments`的错误码。
    """
    binding = definition.binding
    if (
        invocation.tool_version != binding.tool_version
        or invocation.tool_fingerprint != binding.tool_fingerprint
    ):
        raise KernelError("trusted_tool_contract_changed", "调用的Trusted Tool契约已经变化")
    arguments, normalized = decode_model_arguments(
        invocation.arguments,
        lambda raw: decode_action_arguments(definition, raw),
        lambda: (
            definition.input_schema
            if definition.input_schema is not None
            else definition.input_model.model_json_schema()
        ),
    )
    return invocation.model_copy(update={"arguments": normalized}), arguments


def _load_existing_route(
    audit: SQLiteActionAuditStore,
    invocation: CodingActionInvocation,
    binding: TrustedToolBinding,
) -> ActionRouteSnapshot | None:
    """读取该调用ID已有的Route；没有时返回None，调用或绑定与已有计划不同时拒绝。

    Args:
        audit: 审计库。
        invocation: 参数已规范化的调用。
        binding: 当前注册的绑定。

    Returns:
        已有的Route投影；该调用ID还没有计划时为None。

    Raises:
        KernelError: `action_invocation_conflict`已有计划的调用或绑定与本次不同；读取审计库的
            其他错误（例如`action_audit_store_corrupt`）原样抛出。
    """
    try:
        existing = audit.load(invocation.invocation_id)
    except KernelError as error:
        if error.code == "action_route_not_found":
            return None
        raise
    if existing.plan.invocation != invocation or existing.plan.binding != binding:
        raise KernelError("action_invocation_conflict", "Action调用标识已经绑定其他计划")
    return existing


def external_action_identity(
    invocation: CodingActionInvocation, binding: TrustedToolBinding
) -> UUID | None:
    """由调用ID与绑定摘要确定性导出外部效果的稳定身份；不靠外部对账的Tool没有该身份。

    同一调用重复规划得到同一个值，执行器返回的结论必须带回它。它只是标识，不签发权限。

    Args:
        invocation: 调用请求，取其`invocation_id`。
        binding: Tool绑定，取其`binding_digest`与`recovery_mode`。

    Returns:
        `recovery_mode`为`external_reconcile`时返回
        `uuid5(_EXTERNAL_ACTION_NAMESPACE, "<调用ID>:<绑定摘要>")`；其余Tool返回None。
    """
    return (
        uuid5(_EXTERNAL_ACTION_NAMESPACE, f"{invocation.invocation_id}:{binding.binding_digest}")
        if binding.recovery_mode == "external_reconcile"
        else None
    )


def _build_route(
    invocation: CodingActionInvocation,
    binding: TrustedToolBinding,
    resources: tuple[CanonicalActionResource, ...],
    context: ActionPlanningContext,
    decision: ExecutionPolicyBinding,
    workspace: WorkspaceSnapshot | WorkspaceSnapshotV2,
) -> ActionRoutePlan:
    """组装Execution Plan与Route计划并计算指纹；Workspace快照是第2版时生成第2版计划。

    Args:
        invocation: 参数已规范化的调用。
        binding: Tool绑定。
        resources: 已排序、去重的规范资源。
        context: 规划上下文，提供环境、Secret、Sandbox与能力证据。
        decision: 策略决定。
        workspace: 捕获的Workspace快照。

    Returns:
        通过全部合同校验、指纹正确的Route计划（第1版或第2版）。

    Raises:
        pydantic.ValidationError: 组装出的计划不符合合同，例如资源超过512项。
    """
    execution = _build_execution_plan(invocation, binding, context, decision, workspace)
    external_action_id = external_action_identity(invocation, binding)
    identities = [
        (item.kind, item.access, item.identifier_sha256, item.attributes_sha256)
        for item in resources
    ]
    route_type = (
        ActionRoutePlanV2 if isinstance(workspace, WorkspaceSnapshotV2) else ActionRoutePlan
    )
    candidate = route_type.model_construct(
        _fields_set=None,
        invocation=invocation,
        binding=binding,
        resources=resources,
        resources_sha256=canonical_digest(identities),
        execution=execution,
        external_action_id=external_action_id,
        fingerprint="0" * 64,
    )
    return route_type(
        **candidate.model_dump(exclude={"fingerprint"}),
        fingerprint=action_route_plan_fingerprint(candidate),
    )


def _build_execution_plan(
    invocation: CodingActionInvocation,
    binding: TrustedToolBinding,
    context: ActionPlanningContext,
    decision: ExecutionPolicyBinding,
    workspace: WorkspaceSnapshot | WorkspaceSnapshotV2,
) -> ExecutionPlanV2:
    """由绑定与规范化的调用组装Execution Intent，再按快照版本生成Execution Plan。

    第2版快照生成第3版Execution Plan，第1版快照生成第2版；计划ID沿用调用ID。效果类别与风险等级
    取自绑定，不取自调用方。

    Args:
        invocation: 参数已规范化的调用。
        binding: Tool绑定。
        context: 规划上下文；环境变量只以摘要进入计划，Secret只记录名称、版本与目标。
        decision: 策略决定。
        workspace: 捕获的Workspace快照。

    Returns:
        不可变的Execution Plan（第2版或第3版）。
    """
    intent = ExecutionIntent(
        source=binding.source,
        source_id=binding.source_id,
        tool=binding.tool,
        tool_version=binding.tool_version,
        tool_fingerprint=binding.tool_fingerprint,
        arguments=invocation.arguments,
        effect_class=binding.effect_class,
        risk_level=binding.risk_level,
        idempotency_key=invocation.idempotency_key,
    )
    if isinstance(workspace, WorkspaceSnapshotV2):
        return build_execution_plan_v3(
            intent,
            workspace,
            environment=context.environment,
            secrets=context.secrets,
            sandbox=context.sandbox,
            policy=decision,
            capabilities=context.capabilities,
            plan_id=invocation.invocation_id,
        )
    return build_execution_plan_v2(
        intent,
        workspace,
        environment=context.environment,
        secrets=context.secrets,
        sandbox=context.sandbox,
        policy=decision,
        capabilities=context.capabilities,
        plan_id=invocation.invocation_id,
    )


def _canonical_resources(
    resources: Sequence[CanonicalActionResource],
) -> tuple[CanonicalActionResource, ...]:
    """重新校验Resolver给出的资源，按规范顺序排序并拒绝重复。

    Args:
        resources: Resolver声明的资源，可能是未经校验构造的对象。

    Returns:
        经JSON往返重新校验、按(种类, 访问方式, 标识摘要, 属性摘要)排序的资源。

    Raises:
        KernelError: `action_resource_invalid`任一资源不符合合同；`action_resource_duplicate`
            存在完全相同的资源。
    """
    try:
        checked = tuple(
            CanonicalActionResource.model_validate_json(item.model_dump_json())
            for item in resources
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("action_resource_invalid", "Action规范资源无效") from None
    selected = tuple(
        sorted(
            checked,
            key=lambda item: (
                item.kind,
                item.access,
                item.identifier_sha256,
                item.attributes_sha256,
            ),
        )
    )
    if len(set(selected)) != len(selected):
        raise KernelError("action_resource_duplicate", "Action规范资源重复")
    return selected


def _find_sensitive_path(value: object, path: str = "") -> str | None:
    """返回参数里第一个疑似承载明文凭据的字段路径，没有时为None。

    只看字段名，不看值：名称归一为小写蛇形后命中`_SENSITIVE_KEYS`（如`apiKey`、`db_password`）。
    归一规则：`-`换成`_`，小写字母或数字后紧跟大写字母处插入`_`，再转小写。深度优先遍历对象与
    数组，按出现顺序返回第一个命中。

    Args:
        value: 待检查的参数值（对象、数组或标量）。
        path: `value`在整个参数里的路径，顶层为空字符串；对象成员用`.`连接，数组元素用`[下标]`。

    Returns:
        第一个命中的字段路径，例如`headers.authorization`；没有命中时为None。
    """
    if isinstance(value, dict):
        for key, child in value.items():
            normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key).replace("-", "_")).lower()
            current = f"{path}.{key}" if path else str(key)
            if normalized in _SENSITIVE_KEYS or any(
                normalized.endswith(f"_{sensitive}") for sensitive in _SENSITIVE_KEYS
            ):
                return current
            found = _find_sensitive_path(child, current)
            if found is not None:
                return found
    elif isinstance(value, list | tuple):
        for index, child in enumerate(value):
            found = _find_sensitive_path(child, f"{path}[{index}]")
            if found is not None:
                return found
    return None
