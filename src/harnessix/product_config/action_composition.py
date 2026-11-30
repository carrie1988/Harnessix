"""产品Trusted Action组合：从同一能力事实构造目录、Router与Agent Gateway。"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from harnessix.agent.runtime import ApprovalResponder
from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.delivery.rollback_action import (
    WORKSPACE_ROLLBACK_TOOL,
    WorkspaceRollbackTransactionPlanner,
    build_workspace_rollback_definition,
    workspace_rollback_binding,
    workspace_rollback_descriptor,
)
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.delivery.trusted_action import (
    WORKSPACE_PATCH_TOOL,
    WorkspacePatchTransactionPlanner,
    build_workspace_patch_definition,
    workspace_patch_descriptor,
    workspace_patch_executor_evidence,
    workspace_patch_supported,
)
from harnessix.delivery.workspace_patch_compact import WorkspacePatchContract
from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import (
    ExecutionCapabilityEvidenceV2,
    SandboxBindingV2,
    canonical_digest,
)
from harnessix.execution.planner import build_capability_evidence_v2
from harnessix.product_config.action_catalog import (
    ProductActionCatalog,
    ProductActionCatalogEntry,
)
from harnessix.product_config.action_contracts import (
    ProductActionCapabilityEvidence,
    ProductActionCapabilityReport,
    ProductActionConfigV1,
    build_product_action_capability,
    build_product_action_capability_report,
)
from harnessix.product_config.host_process_action import HostProcessOutputProvider
from harnessix.product_config.native_process import (
    NativeProcessProfileProbeResult,
    VerifiedNativeProcessProfile,
    build_native_process_definition,
    native_tool_name,
)
from harnessix.product_config.process_action import (
    ProductProcessOutputProvider,
    build_product_process_definition,
)
from harnessix.product_config.process_profile import (
    ProductProcessProfileProbeResult,
    VerifiedProductProcessProfile,
    process_tool_name,
)
from harnessix.product_config.sandbox_approval import sandboxed_command_responder
from harnessix.product_config.task_dependencies import TaskDependencyEnvironments
from harnessix.product_config.workspace_patch_review import WorkspacePatchReviewProvider
from harnessix.product_config.workspace_rollback import (
    WorkspaceRollbackReviewProvider,
    authorize_workspace_rollback,
)
from harnessix.secrets.provider import SecretProvider
from harnessix.secrets.publication import SecretPublicationScope
from harnessix.thread.models import Thread, ToolCallContent
from harnessix.trusted_actions.agent_gateway import (
    RouterBackedAgentActionGateway,
    TrustedActionReviewProvider,
)
from harnessix.trusted_actions.router import (
    ActionPlanningContext,
    TrustedActionDefinition,
    TrustedActionRouter,
)
from harnessix.workspace.contracts import PlatformKind
from harnessix.workspace.leases import WorkspaceLeaseStore
from harnessix.workspace.snapshot import capture_workspace_snapshot


@dataclass(frozen=True, slots=True)
class FixedProductActionEnvironment:
    """固定Workspace身份及本机执行能力；拒绝其他Thread根或漂移后的身份。"""

    root: Path
    workspace_id: str
    platform: PlatformKind
    capabilities: ExecutionCapabilityEvidenceV2
    sandbox: SandboxBindingV2

    def workspace_root(self, workspace_id: str) -> Path:
        """把计划里的Workspace标识解析成工作区根；只认本次启动固定的那一个。

        Raises:
            KernelError: `product_workspace_mismatch`，标识不是固定工作区的标识。
        """
        if workspace_id != self.workspace_id:
            raise KernelError("product_workspace_mismatch", "Action计划不属于固定产品Workspace")
        return self.root

    def context(self, thread_workspace: str) -> ActionPlanningContext:
        """为一次调用给出规划Context：固定工作区根，加Host Guard的沙箱绑定与能力证据。

        Args:
            thread_workspace: 发起调用的会话记录的工作区路径；解析链接后必须就是固定工作区根。

        Raises:
            KernelError: `product_workspace_mismatch`，路径不可用或不是固定工作区。
        """
        try:
            selected = Path(thread_workspace).resolve(strict=True)
        except (OSError, RuntimeError):
            raise KernelError("product_workspace_mismatch", "Thread Workspace不可用") from None
        if selected != self.root:
            raise KernelError("product_workspace_mismatch", "Thread不属于固定产品Workspace")
        return ActionPlanningContext(
            workspace_root=self.root,
            sandbox=self.sandbox,
            capabilities=self.capabilities,
        )


@dataclass(frozen=True, slots=True)
class ProductActionComposition:
    """一次启动冻结的统一Action能力报告、目录和可选Agent Gateway。"""

    report: ProductActionCapabilityReport
    catalog: ProductActionCatalog
    gateway: RouterBackedAgentActionGateway | None
    # 本机沙箱内命令的系统自动批准；没有沙箱命令时为None（ADR 0113）。
    approval_responder: ApprovalResponder | None = None


def build_fixed_product_action_environment(root: Path) -> FixedProductActionEnvironment:
    """探测本机平台并冻结固定Workspace身份、Host Guard与能力证据。"""

    platform: PlatformKind = "windows" if os.name == "nt" else "posix"
    snapshot = capture_workspace_snapshot(root, platform=platform)
    capabilities = build_capability_evidence_v2(
        platform=platform,
        provider="native-product-actions",
        provider_version="1",
        sandbox_levels=("host_guarded",),
        network_modes=("none",),
        supports_pty=False,
        supports_background=False,
        supports_process_tree=True,
        provider_evidence_digest=canonical_digest(
            {
                "provider": "native-product-actions",
                "version": "1",
                "platform": platform,
            }
        ),
    )
    sandbox = SandboxBindingV2(
        level="host_guarded",
        backend="host",
        backend_version="1",
        network="none",
        capability_digest=capabilities.evidence_digest,
        profile_digest=canonical_digest(
            {"profile": "product-workspace-patch", "platform": platform}
        ),
    )
    return FixedProductActionEnvironment(
        root=root.resolve(strict=True),
        workspace_id=snapshot.workspace_id,
        platform=platform,
        capabilities=capabilities,
        sandbox=sandbox,
    )


def _workspace_patch_component(
    config: ProductActionConfigV1,
    environment: FixedProductActionEnvironment,
    transactions: SQLiteWorkspaceTransactionStore,
    leases: WorkspaceLeaseStore,
    patch_contract: WorkspacePatchContract,
) -> tuple[ProductActionCapabilityEvidence, ProductActionCatalogEntry | None]:
    """工作区Patch能力的证据与可执行条目；配置关闭或本机不支持时只有“省略”证据、没有条目。"""
    reason = (
        "disabled"
        if not config.workspace_patch_enabled
        else "verified"
        if environment.platform == ("windows" if os.name == "nt" else "posix")
        and workspace_patch_supported(environment.root)
        else "platform_not_supported"
    )
    if reason != "verified":
        return (
            build_product_action_capability(
                capability_id=WORKSPACE_PATCH_TOOL,
                kind="workspace_patch",
                status="omitted",
                reason_code=reason,
                platform=environment.platform,
            ),
            None,
        )
    definition = build_workspace_patch_definition(
        transactions,
        leases,
        environment.workspace_root,
        contract=patch_contract,
    )
    evidence = build_product_action_capability(
        capability_id=definition.binding.tool,
        kind="workspace_patch",
        status="verified",
        reason_code="verified",
        platform=environment.platform,
        binding_digest=definition.binding.binding_digest,
        executor_evidence_digest=workspace_patch_executor_evidence(),
    )
    return (
        evidence,
        ProductActionCatalogEntry(
            description=workspace_patch_descriptor(patch_contract).description,
            definition=definition,
            evidence=evidence,
        ),
    )


def _process_components(
    config: ProductActionConfigV1,
    probes: tuple[ProductProcessProfileProbeResult, ...],
    environment: FixedProductActionEnvironment,
    router: TrustedActionRouter,
    secrets: SecretProvider | None,
    artifacts: SQLiteArtifactStore,
    *,
    artifact_workspace_scope: str,
    dependency_environments: TaskDependencyEnvironments | None = None,
) -> tuple[
    tuple[ProductActionCapabilityEvidence, ...],
    tuple[ProductActionCatalogEntry, ...],
    dict[str, VerifiedProductProcessProfile],
    dict[str, ProductProcessOutputProvider],
]:
    """把每个Profile探测结果一次性收敛为省略事实或完整可执行组件。"""

    if tuple(item.profile for item in probes) != config.process_profiles:
        raise KernelError("product_process_probe_mismatch", "Process Profile探测集合与配置不一致")
    evidence: list[ProductActionCapabilityEvidence] = []
    entries: list[ProductActionCatalogEntry] = []
    owners: dict[str, VerifiedProductProcessProfile] = {}
    outputs: dict[str, ProductProcessOutputProvider] = {}
    for probe in probes:
        tool = process_tool_name(probe.profile.profile_id, probe.profile.selector_policy)
        if probe.verified is None:
            evidence.append(_omitted_profile_evidence(tool, probe.reason_code, environment))
            continue
        if secrets is None:
            raise KernelError(
                "product_process_probe_mismatch", "Process Profile缺少Secret Provider"
            )
        definition, executor, descriptor = build_product_process_definition(
            probe.verified,
            router,
            environment.workspace_root,
            secrets,
            dependency_environments=dependency_environments,
        )
        capability = _verified_profile_evidence(
            tool, environment, definition, probe.verified.executor_evidence_sha256
        )
        evidence.append(capability)
        entries.append(
            ProductActionCatalogEntry(
                description=descriptor.description,
                definition=definition,
                evidence=capability,
            )
        )
        owners[tool] = probe.verified
        outputs[tool] = ProductProcessOutputProvider(
            executor,
            artifacts,
            workspace_scope=artifact_workspace_scope,
        )
    return tuple(evidence), tuple(entries), owners, outputs


def _native_components(
    config: ProductActionConfigV1,
    probes: tuple[NativeProcessProfileProbeResult, ...],
    environment: FixedProductActionEnvironment,
    router: TrustedActionRouter,
    artifacts: SQLiteArtifactStore,
    *,
    artifact_workspace_scope: str,
) -> tuple[
    tuple[ProductActionCapabilityEvidence, ...],
    tuple[ProductActionCatalogEntry, ...],
    dict[str, VerifiedNativeProcessProfile],
    dict[str, HostProcessOutputProvider],
]:
    """原生Profile探测结果收敛为省略事实或完整可执行组件（ADR 0121）。"""

    if tuple(item.profile for item in probes) != config.native_process_profiles:
        raise KernelError("product_process_probe_mismatch", "原生Profile探测集合与配置不一致")
    evidence: list[ProductActionCapabilityEvidence] = []
    entries: list[ProductActionCatalogEntry] = []
    owners: dict[str, VerifiedNativeProcessProfile] = {}
    outputs: dict[str, HostProcessOutputProvider] = {}
    for probe in probes:
        tool = native_tool_name(probe.profile)
        if probe.verified is None:
            evidence.append(_omitted_profile_evidence(tool, probe.reason_code, environment))
            continue
        definition, executor, descriptor = build_native_process_definition(
            probe.verified, router, environment.workspace_root
        )
        capability = _verified_profile_evidence(
            tool, environment, definition, probe.verified.executor_evidence_sha256
        )
        evidence.append(capability)
        entries.append(
            ProductActionCatalogEntry(
                description=descriptor.description,
                definition=definition,
                evidence=capability,
            )
        )
        owners[tool] = probe.verified
        outputs[tool] = HostProcessOutputProvider(
            executor, artifacts, workspace_scope=artifact_workspace_scope
        )
    return tuple(evidence), tuple(entries), owners, outputs


def _omitted_profile_evidence(
    tool: str, reason_code: str, environment: FixedProductActionEnvironment
) -> ProductActionCapabilityEvidence:
    """进程Profile探测不成立时的能力证据：记为省略，带探测给出的原因码。"""
    return build_product_action_capability(
        capability_id=tool,
        kind="process_profile",
        status="omitted",
        reason_code=reason_code,
        platform=environment.platform,
    )


def _verified_profile_evidence(
    tool: str,
    environment: FixedProductActionEnvironment,
    definition: TrustedActionDefinition,
    executor_evidence_sha256: str,
) -> ProductActionCapabilityEvidence:
    """进程Profile探测成立时的能力证据：记为已验证，带Binding摘要与执行器证据摘要。"""
    return build_product_action_capability(
        capability_id=tool,
        kind="process_profile",
        status="verified",
        reason_code="verified",
        platform=environment.platform,
        binding_digest=definition.binding.binding_digest,
        executor_evidence_digest=executor_evidence_sha256,
    )


def _planning_context(
    environment: FixedProductActionEnvironment,
    process_owners: dict[str, VerifiedProductProcessProfile],
    thread_workspace: str,
    tool: str,
    native_owners: Mapping[str, VerifiedNativeProcessProfile] = MappingProxyType({}),
) -> ActionPlanningContext:
    """按工具选规划Context：命令工具用各自Profile探测得到的沙箱、能力、环境（容器Profile另带
    凭据绑定），其余工具用固定产品环境的Host Guard Context。
    """
    base = environment.context(thread_workspace)
    native = native_owners.get(tool)
    if native is not None:
        return ActionPlanningContext(
            workspace_root=base.workspace_root,
            sandbox=native.sandbox,
            capabilities=native.capabilities,
            environment=native.environment,
        )
    owner = process_owners.get(tool)
    if owner is None:
        return base
    return ActionPlanningContext(
        workspace_root=base.workspace_root,
        sandbox=owner.sandbox,
        capabilities=owner.capabilities,
        environment=owner.environment,
        secrets=owner.secret_bindings,
    )


def _product_call_context(
    environment: FixedProductActionEnvironment,
    process_owners: dict[str, VerifiedProductProcessProfile],
    thread: Thread,
    call: ToolCallContent,
    router: TrustedActionRouter,
    transactions: SQLiteWorkspaceTransactionStore,
    dependency_environments: TaskDependencyEnvironments | None = None,
    native_owners: Mapping[str, VerifiedNativeProcessProfile] = MappingProxyType({}),
) -> ActionPlanningContext:
    """只在正式产品入口验证回滚原会话归属，先于资源解析与私有Blob读取。"""
    base = _planning_context(
        environment, process_owners, thread.workspace, call.tool, native_owners
    )
    owner = process_owners.get(call.tool)
    if owner is not None and owner.profile.persistent_dependencies:
        if dependency_environments is None:
            raise KernelError("task_dependencies_unavailable", "任务依赖目录尚未绑定宿主Registry")
        base = replace(
            base,
            external_roots=dependency_environments.for_thread(thread.thread_id, owner.profile),
        )
    if (
        call.tool in {WORKSPACE_PATCH_TOOL, WORKSPACE_ROLLBACK_TOOL}
        and router._snapshot_ports is not None
    ):
        base = replace(base, snapshot_ports=router._snapshot_ports)
    if call.tool == WORKSPACE_ROLLBACK_TOOL:
        authorize_workspace_rollback(thread, call, router, transactions)
    return base


def _rollback_component(
    patch: ProductActionCapabilityEvidence,
    environment: FixedProductActionEnvironment,
    transactions: SQLiteWorkspaceTransactionStore,
    leases: WorkspaceLeaseStore,
) -> tuple[ProductActionCapabilityEvidence, ProductActionCatalogEntry | None]:
    """原Patch门控制回滚广告、证据与可执行注册，不新增配置权限。"""

    rollback_binding = workspace_rollback_binding()
    rollback_evidence = build_product_action_capability(
        capability_id=WORKSPACE_ROLLBACK_TOOL,
        kind="workspace_patch",
        status=patch.status,
        reason_code=patch.reason_code,
        platform=environment.platform,
        binding_digest=rollback_binding.binding_digest if patch.status == "verified" else None,
        executor_evidence_digest=workspace_patch_executor_evidence()
        if patch.status == "verified"
        else None,
    )
    rollback_entry = (
        None
        if patch.status != "verified"
        else ProductActionCatalogEntry(
            description=workspace_rollback_descriptor().description,
            definition=build_workspace_rollback_definition(
                transactions, leases, environment.workspace_root
            ),
            evidence=rollback_evidence,
        )
    )
    return rollback_evidence, rollback_entry


def _compose_product_actions(
    config: ProductActionConfigV1,
    environment: FixedProductActionEnvironment,
    router: TrustedActionRouter,
    transactions: SQLiteWorkspaceTransactionStore,
    leases: WorkspaceLeaseStore,
    artifacts: SQLiteArtifactStore,
    *,
    artifact_workspace_scope: str,
    process_probes: tuple[ProductProcessProfileProbeResult, ...] = (),
    secrets: SecretProvider | None = None,
    secret_scope: SecretPublicationScope | None = None,
    patch_contract: WorkspacePatchContract = "standard",
    dependency_environments: TaskDependencyEnvironments | None = None,
    native_probes: tuple[NativeProcessProfileProbeResult, ...] = (),
) -> ProductActionComposition:
    """从统一配置和探测结果原子安装Patch、固定Container Process与原生Process能力。

    步骤：
    1. 分别装配工作区Patch、回滚、容器Profile与原生Profile的组件（能力证据、目录条目、执行所需
       的Owner与输出发布器）；
    2. 证据与目录条目各按能力标识排序，生成能力报告与目录，并把目录注册进Router；
    3. 没有任何可执行条目时返回不带Gateway的组合；
    4. 否则为命令工具与补丁工具设定展示方式与审批Review，组装Gateway；有本机沙箱命令时附带
       沙箱内命令的自动批准。
    """

    patch_evidence, patch_entry = _workspace_patch_component(
        config,
        environment,
        transactions,
        leases,
        patch_contract,
    )
    rollback_evidence, rollback_entry = _rollback_component(
        patch_evidence, environment, transactions, leases
    )
    process_evidence, process_entries, process_owners, outputs = _process_components(
        config,
        process_probes,
        environment,
        router,
        secrets,
        artifacts,
        artifact_workspace_scope=artifact_workspace_scope,
        dependency_environments=dependency_environments,
    )
    native_evidence, native_entries, native_owners, native_outputs = _native_components(
        config,
        native_probes,
        environment,
        router,
        artifacts,
        artifact_workspace_scope=artifact_workspace_scope,
    )
    evidence = tuple(
        sorted(
            (patch_evidence, rollback_evidence, *process_evidence, *native_evidence),
            key=lambda item: item.capability_id,
        )
    )
    present_patch_entries = (item for item in (patch_entry, rollback_entry) if item is not None)
    entries = tuple(
        sorted(
            (*present_patch_entries, *process_entries, *native_entries),
            key=lambda item: item.evidence.capability_id,
        )
    )
    report = build_product_action_capability_report(config, evidence)
    catalog = ProductActionCatalog(report, entries)
    catalog.install(router)
    if not entries:
        return ProductActionComposition(report, catalog, None)

    presentations: dict[str, Literal["patch_batch", "process"]] = {
        tool: "process" for tool in (*process_owners, *native_owners)
    }
    reviews: dict[str, TrustedActionReviewProvider] = {}
    if patch_entry is not None:
        presentations[WORKSPACE_PATCH_TOOL] = "patch_batch"
        presentations[WORKSPACE_ROLLBACK_TOOL] = "patch_batch"
        reviews = _workspace_review_providers(
            transactions, environment, artifacts, artifact_workspace_scope
        )
    gateway = RouterBackedAgentActionGateway(
        router,
        catalog.definitions(),
        lambda thread, _turn, call: _product_call_context(
            environment,
            process_owners,
            thread,
            call,
            router,
            transactions,
            dependency_environments,
            native_owners,
        ),
        presentations=presentations,
        reviews=reviews,
        outputs={**outputs, **native_outputs},
        secret_scope=secret_scope,
        owns_secret_scope=True,
    )
    sandboxed = any(owner.native_sandbox is not None for owner in native_owners.values())
    return ProductActionComposition(
        report,
        catalog,
        gateway,
        sandboxed_command_responder(router) if sandboxed else None,
    )


def _workspace_review_providers(
    transactions: SQLiteWorkspaceTransactionStore,
    environment: FixedProductActionEnvironment,
    artifacts: SQLiteArtifactStore,
    workspace_scope: str,
) -> dict[str, TrustedActionReviewProvider]:
    """工作区Patch与回滚两个工具的审批Review：各自保存精确事务，并把完整Diff发布为Artifact。"""
    return {
        WORKSPACE_PATCH_TOOL: WorkspacePatchReviewProvider(
            WorkspacePatchTransactionPlanner(transactions, environment.workspace_root),
            artifacts,
            workspace_scope=workspace_scope,
        ),
        WORKSPACE_ROLLBACK_TOOL: WorkspaceRollbackReviewProvider(
            WorkspaceRollbackTransactionPlanner(transactions, environment.workspace_root),
            artifacts,
            workspace_scope=workspace_scope,
        ),
    }


def build_product_action_composition(
    config: ProductActionConfigV1,
    environment: FixedProductActionEnvironment,
    router: TrustedActionRouter,
    transactions: SQLiteWorkspaceTransactionStore,
    leases: WorkspaceLeaseStore,
    artifacts: SQLiteArtifactStore,
    *,
    artifact_workspace_scope: str,
    process_probes: tuple[ProductProcessProfileProbeResult, ...] = (),
    secrets: SecretProvider | None = None,
    patch_contract: WorkspacePatchContract = "standard",
    dependency_environments: TaskDependencyEnvironments | None = None,
    native_probes: tuple[NativeProcessProfileProbeResult, ...] = (),
) -> ProductActionComposition:
    """已验证Profile的执行与公开共用原版本快照；失败和Gateway关闭均释放材料。

    把Action配置与探测结果装配成能力报告、目录和Gateway，并把已验证的定义注册进Router。
    已验证的容器Profile声明了凭据时，先把这些凭据读入一个作用域：命令执行与输出公开检查都用
    这一份；装配失败或没有生成Gateway时这里关闭它，否则由Gateway在关闭时释放。

    Args:
        config: Action配置。
        environment: 固定产品环境。
        router: 接收注册的Action Router；它的产品命名空间须还没有注册。
        transactions: 工作区事务库。
        leases: 工作区Lease库。
        artifacts: 发布审批Diff与命令输出的Artifact库。
        artifact_workspace_scope: 上述Artifact所属的工作区范围。
        process_probes: 容器Profile的探测结果，须与配置里的Profile一一对应、顺序相同。
        secrets: 解析容器Profile凭据的Secret Provider。
        patch_contract: 工作区Patch工具参数合同的形态。
        dependency_environments: 持久依赖目录的登记处；有Profile开启持久依赖时必须提供。
        native_probes: 原生Profile的探测结果，同样须与配置一一对应。

    Returns:
        能力报告、目录与Gateway；没有任何已验证能力时Gateway为None。

    Raises:
        KernelError: `product_process_probe_mismatch`，探测结果与配置里的Profile不是同一组，
            或有已验证的容器Profile却没有Secret Provider；目录核对与注册的错误见
            `ProductActionCatalog`。
    """
    bindings = tuple(
        binding
        for probe in process_probes
        if probe.verified is not None
        for binding in probe.verified.secret_bindings
    )
    scope = SecretPublicationScope(bindings, secrets) if bindings and secrets is not None else None
    try:
        result = _compose_product_actions(
            config,
            environment,
            router,
            transactions,
            leases,
            artifacts,
            artifact_workspace_scope=artifact_workspace_scope,
            process_probes=process_probes,
            secrets=scope if scope is not None else secrets,
            secret_scope=scope,
            patch_contract=patch_contract,
            dependency_environments=dependency_environments,
            native_probes=native_probes,
        )
        if result.gateway is None and scope is not None:
            scope.close()
        return result
    except BaseException:
        if scope is not None:
            scope.close()
        raise


def build_workspace_patch_composition(
    config: ProductActionConfigV1,
    environment: FixedProductActionEnvironment,
    router: TrustedActionRouter,
    transactions: SQLiteWorkspaceTransactionStore,
    leases: WorkspaceLeaseStore,
    artifacts: SQLiteArtifactStore,
    *,
    artifact_workspace_scope: str,
) -> ProductActionComposition:
    """兼容现有Patch专项测试；正式产品统一使用build_product_action_composition。"""

    return build_product_action_composition(
        config,
        environment,
        router,
        transactions,
        leases,
        artifacts,
        artifact_workspace_scope=artifact_workspace_scope,
    )
