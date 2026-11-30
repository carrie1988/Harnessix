"""固定Product Process Profile的公共Tool、可信执行器和输出发布器。"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal, cast
from uuid import UUID, uuid5

from pydantic import BaseModel, JsonValue, ValidationError

from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ToolDescriptor
from harnessix.execution.planner import bind_environment
from harnessix.processes.supervision_contracts import ProcessLease
from harnessix.processes.supervision_planner import build_process_spec
from harnessix.processes.trusted_output import (
    TrustedProcessOutputDocument,
    build_trusted_process_output,
    recorded_process_public_output,
    trusted_process_public_output,
)
from harnessix.sandbox.contracts import ContainerExecutionSpec
from harnessix.sandbox.planner import build_container_command, build_container_execution
from harnessix.secrets.provider import SecretProvider, resolve_secret_environment
from harnessix.thread.models import Thread, ToolCallContent, Turn
from harnessix.trusted_actions.contracts import (
    ActionExecutionOutcome,
    ActionRoutePlan,
    ActionRouteSnapshot,
    CanonicalActionResource,
)
from harnessix.trusted_actions.router import (
    ActionPlanningContext,
    ResolvedAction,
    TrustedActionDefinition,
    TrustedActionRouter,
    canonical_action_resource,
)
from harnessix.workspace.contracts import ResourceAccess, WorkspaceResourceRequest

from .action_contracts import ProductProcessProfile
from .process_command import (
    RunCommandInput,
    decode_run_command,
)
from .process_profile import (
    VerifiedProductProcessProfile,
    process_executor_id,
)

# 工具合同在`process_tool`；`decode_run_profile`仍从本模块显式导出，评测包按原路径导入它。
from .process_tool import (
    RunProfileInput,
    process_profile_descriptor,
    product_process_binding,
)
from .process_tool import decode_run_profile as decode_run_profile
from .task_dependencies import TaskDependencyEnvironments

# 命令输出Artifact标识的UUIDv5命名空间：同一计划重复发布得到同一个Artifact标识。
_ACTION_OUTPUT_NAMESPACE = UUID("ee9ec0c4-2584-41d2-a82d-7679d687b20c")
# 把计划里的Workspace标识解析成工作区根；标识不属于本次启动的工作区时抛出。
WorkspaceRootResolver = Callable[[str], Path]


def _decode_arguments(
    profile: ProductProcessProfile,
    arguments: dict[str, JsonValue],
) -> RunProfileInput | RunCommandInput:
    """按Profile的选择器策略选用通用命令或固定检查的解码器。"""
    if profile.selector_policy == "shell_command":
        return decode_run_command(profile.profile_id, arguments)
    return decode_run_profile(profile.profile_id, profile.selector_policy, arguments)


def _arguments(
    value: BaseModel,
    owner: VerifiedProductProcessProfile,
) -> RunProfileInput | RunCommandInput:
    """把Router交来的参数模型重新按本Profile的合同解码。

    不符时报`process_profile_arguments_invalid`。
    """
    try:
        dumped = cast(dict[str, JsonValue], value.model_dump(mode="json"))
        return _decode_arguments(owner.profile, dumped)
    except (ValidationError, ValueError, TypeError):
        raise KernelError(
            "process_profile_arguments_invalid", "Process Profile参数类型不一致"
        ) from None


def resolve_run_profile(
    owner: VerifiedProductProcessProfile,
    arguments: RunProfileInput | RunCommandInput,
    context: ActionPlanningContext,
    *,
    dependency_environments: TaskDependencyEnvironments | None = None,
    allow_quarantined: bool = False,
) -> ResolvedAction:
    """绑定固定Profile、只读Workspace、Owner能力和Secret版本资源。

    Args:
        owner: 已验证的容器Profile。
        arguments: 已解码的工具参数。
        context: 规划Context；它的沙箱、能力、环境与凭据必须就是该Profile探测得到的那一组。
        dependency_environments: 持久依赖目录的登记处；Profile开启持久依赖时必须提供。
        allow_quarantined: 是否接受已被隔离的依赖目录；只有对账路径传True。

    Returns:
        这次调用声明使用的资源：进程执行、工作区只读、各凭据，以及（开启持久依赖时）依赖目录。

    Raises:
        KernelError: `process_profile_arguments_invalid`，参数与Profile的合同不符；
            `process_profile_context_mismatch`，Context不是该Profile的那一组；
            `task_dependencies_unavailable`，需要依赖目录却没有登记处；
            以及依赖目录校验的错误。
    """

    arguments = _arguments(arguments, owner)
    _require_profile_context(owner, context)
    _validate_dependency_roots(
        owner, context, dependency_environments, allow_quarantined=allow_quarantined
    )
    resources = _process_resources(owner, arguments)
    workspace_resources = [WorkspaceResourceRequest(path=".", access="read")]
    for location in context.external_roots or {}:
        resources.extend(_dependency_resources(location))
        workspace_resources.extend(_dependency_workspace_requests(location))
    return ResolvedAction(
        resources=tuple(resources),
        workspace_resources=tuple(workspace_resources),
    )


def _require_profile_context(
    owner: VerifiedProductProcessProfile, context: ActionPlanningContext
) -> None:
    """要求规划Context就是该Profile探测得到的那一组：工作目录为`.`，能力、沙箱、环境与凭据绑定都相同。

    Raises:
        KernelError: `process_profile_context_mismatch`，任一项不同。
    """
    if (
        context.cwd != "."
        or context.capabilities != owner.capabilities
        or context.sandbox != owner.sandbox
        or dict(context.environment) != dict(owner.environment)
        or context.secrets != owner.secret_bindings
    ):
        raise KernelError("process_profile_context_mismatch", "Process Profile规划上下文不匹配")


def _validate_dependency_roots(
    owner: VerifiedProductProcessProfile,
    context: ActionPlanningContext,
    dependency_environments: TaskDependencyEnvironments | None,
    *,
    allow_quarantined: bool,
) -> None:
    """校验Context里的外部目录：开启持久依赖的Profile必须带登记过的依赖目录，其余Profile不能带外部目录。

    Raises:
        KernelError: `task_dependencies_unavailable`，开启了持久依赖却没有依赖目录登记处；
            `process_profile_context_mismatch`，未开启持久依赖却带了外部目录；以及
            `TaskDependencyEnvironments.validate`抛出的依赖目录校验错误。
    """
    if owner.profile.persistent_dependencies:
        if dependency_environments is None:
            raise KernelError("task_dependencies_unavailable", "任务依赖目录尚未绑定宿主Registry")
        dependency_environments.validate(
            cast(
                Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]],
                context.external_roots,
            ),
            owner.profile,
            allow_quarantined=allow_quarantined,
        )
    elif context.external_roots is not None:
        raise KernelError("process_profile_context_mismatch", "Process Profile规划上下文不匹配")


def _process_resources(
    owner: VerifiedProductProcessProfile, arguments: RunProfileInput | RunCommandInput
) -> list[CanonicalActionResource]:
    """这次调用声明使用的基本资源：执行该Profile的进程、只读的工作区根，以及每份凭据。

    进程资源的属性记下Profile、镜像核实与Owner能力的摘要，以及调用参数（通用命令记`cmd`，
    固定检查记`selectors`），参数不同的调用因此是不同的资源声明。
    """
    argument_attributes: dict[str, object] = (
        {"cmd": arguments.cmd}
        if isinstance(arguments, RunCommandInput)
        else {"selectors": arguments.selectors}
    )
    resources: list[CanonicalActionResource] = [
        canonical_action_resource(
            kind="process",
            access="execute",
            identifier={"profile": owner.profile.profile_id},
            attributes={
                "profile_sha256": owner.profile.profile_sha256,
                "image_attestation_sha256": owner.image_attestation_sha256,
                "owner_capability_sha256": owner.runtime.capability.digest,
                **argument_attributes,
            },
        ),
        canonical_action_resource(
            kind="workspace",
            access="read",
            identifier={"location": "workspace", "path": "."},
            attributes={"mount": "read_only"},
        ),
    ]
    resources.extend(
        canonical_action_resource(
            kind="secret",
            access="use",
            identifier={"name": binding.name, "target": binding.target},
            attributes={"version": binding.version},
        )
        for binding in owner.secret_bindings
    )
    return resources


def _dependency_resources(location: str) -> list[CanonicalActionResource]:
    """一个外部依赖目录对应的两项资源声明：读与写，容器内目标都是`/harnessix/deps`。"""
    return [
        canonical_action_resource(
            kind="external",
            access=cast(Literal["read", "write"], access),
            identifier={"location": location, "path": "."},
            attributes={"target": "/harnessix/deps"},
        )
        for access in ("read", "write")
    ]


def _dependency_workspace_requests(location: str) -> list[WorkspaceResourceRequest]:
    """一个外部依赖目录对应的三项Workspace资源请求：读、写与执行。"""
    return [
        WorkspaceResourceRequest(location=location, path=".", access=cast(ResourceAccess, access))
        for access in ("read", "write", "execute")
    ]


def _process_execution(
    owner: VerifiedProductProcessProfile,
    route: ActionRoutePlan,
    arguments: RunProfileInput | RunCommandInput,
) -> ContainerExecutionSpec:
    """由固定Profile和批准参数确定性派生Container执行合同。"""

    profile = owner.profile
    supplied = (arguments.cmd,) if isinstance(arguments, RunCommandInput) else arguments.selectors
    argv = (profile.program, *profile.arguments, *supplied)
    command = build_container_command(argv, profile_digest=owner.sandbox_profile.digest)
    process = build_process_spec(
        invocation="argv",
        argv=argv,
        terminal="pipe",
        stdin="closed",
        lifecycle="foreground",
        timeout_seconds=profile.timeout_seconds,
        output_bytes=profile.max_output_bytes,
        input_bytes=0,
        process_id=route.execution.plan_id,
    )
    return build_container_execution(
        command,
        process,
        owner_capability_digest=owner.runtime.capability.digest,
    )


def _validate_process_route(
    owner: VerifiedProductProcessProfile,
    workspace_root: WorkspaceRootResolver,
    route: ActionRoutePlan,
    arguments: RunProfileInput | RunCommandInput,
    dependency_environments: TaskDependencyEnvironments | None,
    *,
    allow_quarantined: bool = False,
) -> Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None:
    """重新解析公共参数并核对Action Route所有安全绑定。"""

    external_roots = None
    if owner.profile.persistent_dependencies:
        if dependency_environments is None:
            raise KernelError("task_dependencies_unavailable", "任务依赖目录尚未绑定宿主Registry")
        external_roots = dependency_environments.for_route(
            route, owner.profile, allow_quarantined=allow_quarantined
        )
    resolved = resolve_run_profile(
        owner,
        arguments,
        ActionPlanningContext(
            workspace_root=workspace_root(route.execution.workspace.workspace_id),
            sandbox=owner.sandbox,
            capabilities=owner.capabilities,
            environment=owner.environment,
            secrets=owner.secret_bindings,
            external_roots=external_roots,
        ),
        dependency_environments=dependency_environments,
        allow_quarantined=allow_quarantined,
    )
    expected = tuple(
        sorted(
            resolved.resources,
            key=lambda item: (
                item.kind,
                item.access,
                item.identifier_sha256,
                item.attributes_sha256,
            ),
        )
    )
    descriptor = process_profile_descriptor(owner.profile)
    if (
        route.binding.tool != descriptor.name
        or route.binding.executor_id != process_executor_id(owner.profile)
        or route.invocation.arguments != arguments.model_dump(mode="json")
        or route.resources != expected
        or route.execution.capabilities != owner.capabilities
        or route.execution.sandbox != owner.sandbox
        or route.execution.environment
        != bind_environment(owner.environment, platform=route.execution.workspace.platform)
        or route.execution.secrets != owner.secret_bindings
    ):
        raise KernelError("process_profile_plan_mismatch", "Process Profile与Action Route不匹配")
    return external_roots


async def _process_output_document(
    owner: VerifiedProductProcessProfile,
    plan_id: UUID,
) -> TrustedProcessOutputDocument:
    """从Owner Ledger及持久输出重建经过摘要校验的终态文档。"""

    lease = owner.runtime.status(plan_id)
    if lease.state not in {"exited", "failed", "unknown"}:
        raise KernelError("process_not_terminal", "Process尚未形成终态输出")
    stdout, stderr = await asyncio.gather(
        owner.runtime.output(plan_id, "stdout"),
        owner.runtime.output(plan_id, "stderr"),
    )
    try:
        return build_trusted_process_output(owner.profile.profile_id, lease, stdout, stderr)
    except ValueError:
        raise KernelError("process_output_corrupt", "Process终态输出与Lease不一致") from None


async def _process_lease_outcome(
    owner: VerifiedProductProcessProfile,
    lease: ProcessLease,
    *,
    origin: Literal["execution", "recovery"],
) -> ActionExecutionOutcome:
    """把Owner终态转换为Router可持久化的确定结果或诚实不确定态。"""

    try:
        document = await _process_output_document(owner, lease.process_id)
    except KernelError:
        return ActionExecutionOutcome(
            kind="unknown" if origin == "execution" else "manual_intervention",
            error_code="process_output_unavailable",
        )
    if lease.state == "unknown":
        kind: Literal["succeeded", "failed", "unknown", "manual_intervention"] = (
            "unknown" if origin == "execution" else "manual_intervention"
        )
        error_code = "process_state_unknown"
    elif lease.state == "failed":
        kind, error_code = "failed", "process_launch_failed"
    elif lease.stop_reason == "exited" and lease.returncode == 0:
        kind, error_code = "succeeded", None
    elif lease.stop_reason == "exited":
        kind, error_code = "failed", "process_nonzero_exit"
    else:
        kind, error_code = (
            "failed",
            {
                "timeout": "process_timeout",
                "cancelled": "process_cancelled",
                "output_limit": "process_output_limit",
                "input_limit": "process_input_limit",
                "io_error": "process_io_error",
                "closed": "process_closed",
                "cleanup_failed": "process_cleanup_failed",
                "host_lost": "process_host_lost",
                "unknown": "process_state_unknown",
                "launch_failed": "process_launch_failed",
            }.get(lease.stop_reason or "unknown", "process_failed"),
        )
    body = document.to_jsonl()
    return ActionExecutionOutcome(
        kind=kind,
        output=trusted_process_public_output(document, include_preview=True),
        artifact_sha256=hashlib.sha256(body).hexdigest(),
        error_code=error_code,
    )


async def _process_execution_failure(
    owner: VerifiedProductProcessProfile,
    plan_id: UUID,
    error: KernelError,
) -> ActionExecutionOutcome:
    """根据可证明的Lease存在性区分前置失败与副作用不确定。"""

    try:
        lease = owner.runtime.status(plan_id)
    except KernelError as missing:
        if missing.code != "process_lease_not_found":
            return ActionExecutionOutcome(kind="unknown", error_code="process_state_unavailable")
        deterministic = {
            "execution_environment_denied",
            "process_spec_invalid",
            "sandbox_binding_invalid",
            "sandbox_binding_changed",
            "sandbox_capability_mismatch",
            "process_capability_mismatch",
            "approval_required",
            "execution_plan_stale",
            "secret_binding_mismatch",
            "secret_unavailable",
            "secret_version_changed",
            "trusted_action_secret_unavailable",
            "process_output_protection_unavailable",
        }
        return ActionExecutionOutcome(
            kind="failed" if error.code in deterministic else "unknown",
            error_code=(
                "process_preflight_failed"
                if error.code in deterministic
                else "process_effect_unknown"
            ),
        )
    return await _process_lease_outcome(owner, lease, origin="execution")


class ProductProcessActionExecutor:
    """从批准的公共参数确定性派生Container执行合同并只经Process Owner运行。"""

    def __init__(
        self,
        owner: VerifiedProductProcessProfile,
        router: TrustedActionRouter,
        workspace_root: WorkspaceRootResolver,
        secrets: SecretProvider,
        *,
        dependency_environments: TaskDependencyEnvironments | None = None,
    ) -> None:
        """绑定一个已验证的容器Profile。

        Args:
            owner: 已验证的容器Profile，含容器运行时。
            router: 用来取本次计划的批准检查点。
            workspace_root: 把计划里的Workspace标识解析成工作区根。
            secrets: 执行时解析凭据的Secret Provider。
            dependency_environments: 持久依赖目录的登记处。

        Raises:
            KernelError: `task_dependencies_unavailable`，Profile开启持久依赖却没有登记处。
        """
        if owner.profile.persistent_dependencies and dependency_environments is None:
            raise KernelError("task_dependencies_unavailable", "任务依赖目录尚未绑定宿主Registry")
        self.owner = owner
        self._router = router
        self._workspace_root = workspace_root
        self._secrets = secrets
        self._dependency_environments = dependency_environments

    def _quarantine_dependencies(self, route: ActionRoutePlan) -> None:
        """把这次调用用的持久依赖目录标记为隔离；Profile没有开启持久依赖时什么都不做。"""
        if self.owner.profile.persistent_dependencies and self._dependency_environments is not None:
            self._dependency_environments.quarantine(route, self.owner.profile)

    def _protect_dependency_outcome(
        self,
        route: ActionRoutePlan,
        outcome: ActionExecutionOutcome,
        *,
        stop_reason: str | None = None,
    ) -> ActionExecutionOutcome:
        """结果不确定，或进程被取消、清理失败、宿主丢失时隔离依赖目录，然后原样返回结果。

        这些情况下无法确定命令把依赖目录写到了什么程度。
        """
        if outcome.kind in {"unknown", "manual_intervention"} or stop_reason in {
            "cancelled",
            "cleanup_failed",
            "host_lost",
            "unknown",
        }:
            self._quarantine_dependencies(route)
        return outcome

    async def execute(
        self,
        route: ActionRoutePlan,
        arguments: BaseModel,
    ) -> ActionExecutionOutcome:
        """实现`TrustedActionExecutor.execute`：核对Route后在容器里运行一次命令并给出结果。

        运行前重新解码参数、重新推导资源并与已批准的Route逐项比对；凭据只在运行期间解析。
        进程层面的失败不抛出而是折算成结果：能确认进程没有启动的前置失败是`failed`，无法确认
        是否产生过效果的是`unknown`。取消与非领域异常照常抛出，抛出前隔离持久依赖目录。

        Raises:
            KernelError: `process_profile_arguments_invalid`、`process_profile_context_mismatch`或
                `process_profile_plan_mismatch`，参数或Route与本Profile不匹配（此时尚未运行）。
        """
        checked = _arguments(arguments, self.owner)
        external_roots = _validate_process_route(
            self.owner, self._workspace_root, route, checked, self._dependency_environments
        )
        execution = _process_execution(self.owner, route, checked)
        checkpoint = self._router.approval(route.execution.plan_id)
        workspace = self._workspace_root(route.execution.workspace.workspace_id)
        try:
            with resolve_secret_environment(
                route.execution.secrets,
                self._secrets,
                platform=route.execution.workspace.platform,
            ) as secrets:
                lease = await self.owner.runtime.run(
                    route.execution,
                    checkpoint,
                    self.owner.sandbox_profile,
                    execution,
                    workspace=workspace,
                    environment=self.owner.environment,
                    intent_arguments=route.invocation.arguments,
                    secrets=secrets,
                    external_roots=external_roots,
                )
            outcome = await _process_lease_outcome(self.owner, lease, origin="execution")
        except asyncio.CancelledError:
            self._quarantine_dependencies(route)
            raise
        except KernelError as error:
            if error.code == "process_cleanup_failed":
                self._quarantine_dependencies(route)
            outcome = await _process_execution_failure(self.owner, route.execution.plan_id, error)
            return self._protect_dependency_outcome(route, outcome)
        except Exception:
            self._quarantine_dependencies(route)
            raise
        return self._protect_dependency_outcome(route, outcome, stop_reason=lease.stop_reason)

    async def reconcile(
        self,
        route: ActionRoutePlan,
        arguments: BaseModel,
    ) -> ActionExecutionOutcome:
        """实现`TrustedActionExecutor.reconcile`：向Process Owner查明一次效果未知的运行。

        不重新执行命令。Owner里没有这次运行的Lease时确定命令从未启动，结果是`failed`；查不清楚时是
        `manual_intervention`并隔离持久依赖目录。已被隔离的依赖目录在对账时可以接受。
        """
        checked = _arguments(arguments, self.owner)
        _validate_process_route(
            self.owner,
            self._workspace_root,
            route,
            checked,
            self._dependency_environments,
            allow_quarantined=True,
        )
        execution = _process_execution(self.owner, route, checked)
        try:
            lease = await self.owner.runtime.reconcile(execution)
            outcome = await _process_lease_outcome(self.owner, lease, origin="recovery")
        except asyncio.CancelledError:
            self._quarantine_dependencies(route)
            raise
        except KernelError as error:
            if error.code == "process_lease_not_found":
                return ActionExecutionOutcome(kind="failed", error_code="process_not_started")
            self._quarantine_dependencies(route)
            return ActionExecutionOutcome(
                kind="manual_intervention",
                error_code="process_reconciliation_failed",
            )
        except Exception:
            self._quarantine_dependencies(route)
            raise
        return self._protect_dependency_outcome(route, outcome, stop_reason=lease.stop_reason)

    async def output_document(self, plan_id: UUID) -> TrustedProcessOutputDocument:
        """从Process Owner的Lease与持久输出重建一次已终结运行的输出文档。

        Raises:
            KernelError: `process_not_terminal`，进程尚未终结；`process_output_corrupt`，
                输出与Lease记录的摘要不一致；以及Lease不存在等Owner错误。
        """
        return await _process_output_document(self.owner, plan_id)


class ProductProcessOutputProvider:
    """把Owner重建正文绑定到Router审计摘要并查询优先发布Artifact。"""

    def __init__(
        self,
        executor: ProductProcessActionExecutor,
        artifacts: SQLiteArtifactStore,
        *,
        workspace_scope: str,
    ) -> None:
        """绑定输出的来源与去处：从`executor`重建正文，发布到`artifacts`的`workspace_scope`下。"""
        self._executor = executor
        self._artifacts = artifacts
        self._workspace_scope = workspace_scope

    async def output(
        self,
        route: ActionRouteSnapshot,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        *,
        expected_output_sha256: str,
        expected_artifact_sha256: str,
        cancel: CancelToken,
    ) -> JsonValue:
        """实现`TrustedActionOutputProvider.output`：重建命令输出、核对审计摘要并归档为Artifact。

        Returns:
            给模型的公开输出，并入归档Artifact的引用信息。

        Raises:
            KernelError: `trusted_action_output_mismatch`，重建的输出与Router审计记录的两个摘要
                对不上；以及重建输出与归档Artifact的错误。
        """
        cancel.checkpoint()
        document = await self._executor.output_document(route.plan.execution.plan_id)
        body = document.to_jsonl()
        # 历史终态只按原Hash恢复v3、v2或v1，不能给旧审计事实追加新预览或重放Process。
        public = recorded_process_public_output(
            document,
            trusted_process_public_output(document, include_preview=True),
            expected_output_sha256,
        )
        if public is None or hashlib.sha256(body).hexdigest() != expected_artifact_sha256:
            raise KernelError("trusted_action_output_mismatch", "Process输出与Router审计摘要不匹配")
        archive = await self._artifacts.archive_action_output(
            thread.thread_id,
            turn.turn_id,
            call,
            body,
            artifact_id=uuid5(_ACTION_OUTPUT_NAMESPACE, str(route.plan.execution.plan_id)),
            workspace_scope=self._workspace_scope,
            expected_sequence=thread.sequence,
        )
        return cast(JsonValue, {**public, **archive})


def build_product_process_definition(
    owner: VerifiedProductProcessProfile,
    router: TrustedActionRouter,
    workspace_root: WorkspaceRootResolver,
    secrets: SecretProvider,
    *,
    dependency_environments: TaskDependencyEnvironments | None = None,
) -> tuple[TrustedActionDefinition, ProductProcessActionExecutor, ToolDescriptor]:
    """从同一动态Schema构造Descriptor、Router Binding与执行器。

    Returns:
        （Router注册用的定义，执行器，展示给模型的工具描述）；三者出自同一份Profile。

    Raises:
        KernelError: `task_dependencies_unavailable`，Profile开启持久依赖却没有登记处。
    """

    descriptor = process_profile_descriptor(owner.profile)
    binding = product_process_binding(owner.profile)
    executor = ProductProcessActionExecutor(
        owner, router, workspace_root, secrets, dependency_environments=dependency_environments
    )

    def execution_external_roots(
        route: ActionRoutePlan,
    ) -> Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]]:
        if dependency_environments is None:
            raise KernelError("task_dependencies_unavailable", "任务依赖目录尚未绑定宿主Registry")
        return dependency_environments.for_route(route, owner.profile)

    def decode(arguments: dict[str, JsonValue]) -> BaseModel:
        return _decode_arguments(owner.profile, arguments)

    def resolve(arguments: BaseModel, context: ActionPlanningContext) -> ResolvedAction:
        return resolve_run_profile(
            owner,
            _arguments(arguments, owner),
            context,
            dependency_environments=dependency_environments,
        )

    input_model = cast(
        type[BaseModel],
        RunCommandInput if owner.profile.selector_policy == "shell_command" else RunProfileInput,
    )
    definition = TrustedActionDefinition(
        binding=binding,
        input_model=input_model,
        resolve=resolve,
        executor=executor,
        input_schema=descriptor.input_schema,
        decode_arguments=decode,
        external_roots=execution_external_roots if owner.profile.persistent_dependencies else None,
    )
    return definition, executor, descriptor
