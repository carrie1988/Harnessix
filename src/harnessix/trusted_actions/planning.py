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
        prepared: 可信准备器已给出的解析结果；提供时不再调用Resolver。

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
    """唯一规范化后的规划算法；异步准备后不得再次调用参数 Decoder。"""
    binding = definition.binding
    existing = _load_existing_route(audit, checked, binding)
    if existing is not None:
        # Audit持有完整Execution Plan，可修复首次规划在第二个Store写入前中断的窗口。
        plans.save_plan(existing.plan.execution)
        return existing
    if definition.agent_prepare is not None and prepared is None:
        raise KernelError("action_preparation_required", "该Action必须经Agent可信准备入口规划")
    if (
        binding.effect_class in {EffectClass.NON_IDEMPOTENT_WRITE, EffectClass.DESTRUCTIVE}
        and checked.idempotency_key is None
    ):
        raise KernelError("idempotency_key_required", "该Action必须携带幂等键")
    try:
        resolved = prepared if prepared is not None else definition.resolve(arguments, context)
    except Exception as error:
        raise sanitize_plan_exception(error, stage="resolve") from None
    resources = _canonical_resources(resolved.resources)
    try:
        decision = policy.evaluate(binding, resources, context.sandbox, context.secrets)
    except Exception as error:
        raise sanitize_plan_exception(error, stage="policy") from None
    workspace = _capture_planned_workspace(context, resolved, definition)
    if resolved.expected_workspace is not None and workspace != resolved.expected_workspace:
        raise KernelError(
            "action_preparation_workspace_changed", "可信准备后Workspace完整观察已变化"
        )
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
    否则捕获第1版。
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
    """本次规划复用同一读取期限和上游Turn取消，不按父项重置。"""
    if context.checkpoint is None:
        return ReadOperation().checkpoint
    operation = NativeReadOperation(context.checkpoint)

    def check() -> None:
        try:
            operation.checkpoint()
        except UpstreamCheckpointError as error:
            raise error.error from None

    return check


def canonical_json_object(value: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """复制并规范化JSON对象，拒绝非有限数字、递归值和非对象结果。"""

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
    """按注册时冻结的Pydantic合同或显式解码器解析参数。"""

    copied = canonical_json_object(arguments)
    if definition.decode_arguments is not None:
        decoded = definition.decode_arguments(copied)
        if not isinstance(decoded, BaseModel):
            raise TypeError("Trusted Tool参数解码器必须返回BaseModel")
        return decoded
    return definition.input_model.model_validate_json(
        json.dumps(copied, ensure_ascii=False, allow_nan=False)
    )


def decode_persisted_action_arguments(
    definition: TrustedActionDefinition, invocation: CodingActionInvocation
) -> BaseModel:
    """持久输入使用原Decoder；任何解码不一致均归类为审计历史损坏。"""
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
    返回参数已规范化的调用与解码出的参数对象。
    """
    binding = definition.binding
    if (
        invocation.tool_version != binding.tool_version
        or invocation.tool_fingerprint != binding.tool_fingerprint
    ):
        raise KernelError("trusted_tool_contract_changed", "调用的Trusted Tool契约已经变化")
    if _find_sensitive_path(invocation.arguments) is not None:
        raise KernelError("raw_secret_rejected", "Action参数包含疑似明文凭据字段")
    try:
        arguments = decode_action_arguments(definition, invocation.arguments)
        dumped = arguments.model_dump(mode="json")
        if type(dumped) is not dict:
            raise ValueError
        normalized = cast(dict[str, JsonValue], dumped)
    except (ValidationError, ValueError, TypeError) as error:
        schema = (
            definition.input_schema
            if definition.input_schema is not None
            else definition.input_model.model_json_schema()
        )
        raise KernelError(
            "tool_invalid_arguments",
            invalid_argument_message(
                schema,
                invocation.arguments,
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
    return invocation.model_copy(update={"arguments": normalized}), arguments


def _load_existing_route(
    audit: SQLiteActionAuditStore,
    invocation: CodingActionInvocation,
    binding: TrustedToolBinding,
) -> ActionRouteSnapshot | None:
    """读取该调用ID已有的Route；没有时返回None，调用或绑定与已有计划不同时拒绝。"""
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
    """组装Execution Plan与Route计划并计算指纹；Workspace快照是第2版时生成第2版计划。"""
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

    第2版快照生成第3版Execution Plan，第1版快照生成第2版；计划ID沿用调用ID。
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
    """重新校验Resolver给出的资源，按规范顺序排序并拒绝重复。"""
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
