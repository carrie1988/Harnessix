"""默认产品Trusted Action Store、Process Owner与能力组合的统一生命周期。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from harnessix.agent.ports import TrustedActionGateway
from harnessix.agent.runtime import ApprovalResponder
from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.delivery.workspace_patch_compact import WorkspacePatchContract
from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.execution.store import SQLiteExecutionPlanStore
from harnessix.processes.owner_protocol import OutputRedactionSource
from harnessix.processes.supervisor import PosixProcessSupervisor, WindowsProcessSupervisor
from harnessix.product_config.action_catalog import ProductActionCatalog
from harnessix.product_config.action_composition import (
    FixedProductActionEnvironment,
    ProductActionComposition,
    build_fixed_product_action_environment,
    build_product_action_composition,
)
from harnessix.product_config.action_contracts import (
    ProductActionCapabilityReport,
    ProductActionConfigV1,
    ProductActionStartupRecoveryReport,
    ProductProcessProfile,
    product_action_startup_recovery_report_digest,
)
from harnessix.product_config.action_owner import product_action_runtime_lock
from harnessix.product_config.action_recovery import scan_product_action_recovery
from harnessix.product_config.extension_composition import (
    NO_EXTENSIONS,
    ProductExtensions,
    ProductExtensionSources,
    open_product_extensions,
)
from harnessix.product_config.native_process import (
    NativeProcessProfileProbeResult,
    probe_native_process_profile,
)
from harnessix.product_config.native_sandbox import NativeSandboxSite
from harnessix.product_config.process_profile import (
    ProductProcessProfileProbeResult,
    probe_product_process_profile,
)
from harnessix.product_config.skill_composition import ProductSkills
from harnessix.product_config.state_owner.owner import ProductStateOwner
from harnessix.product_config.task_dependencies import TaskDependencyEnvironments
from harnessix.sandbox.process_runtime import ProcessSupervisor
from harnessix.secrets.provider import SecretProvider
from harnessix.trusted_actions.agent_gateway import RouterBackedAgentActionGateway
from harnessix.trusted_actions.composite_gateway import CompositeAgentActionGateway
from harnessix.trusted_actions.contracts import ActionExecutionOutcome, ActionRouteSnapshot
from harnessix.trusted_actions.recovery_contracts import (
    ActionRecoveryScanReport,
    ActionRuntimeFence,
)
from harnessix.trusted_actions.router import TrustedActionRouter
from harnessix.trusted_actions.store import SQLiteActionAuditStore
from harnessix.workspace.blob_read_control import WorkspaceBlobReader
from harnessix.workspace.leases import WorkspaceLeaseStore
from harnessix.workspace.snapshot_ports import WorkspaceSnapshotPorts

# 产品内置Action在Router里的来源标识；启动恢复只结算这个来源的Route。
_PRODUCT_ACTION_SOURCE = "harnessix.product"


@dataclass(frozen=True, slots=True)
class ProductActionRuntimeOwner:
    """统一持有一次产品启动的恢复结论、能力视图与Agent Gateway。

    只是`open_default_product_action_runtime`交出的只读视图：底层的Store、Process Owner、
    Gateway与扩展连接都由那个上下文管理器持有，并在它退出时关闭。

    Attributes:
        composition: 当前Action配置对应的能力报告、目录与内置Gateway。
        recovery: 本次启动结算在途Route的汇总。
        fence: 本次启动取得的Action Runtime所有权。
        recovery_scan: 结算之前的跨库完整性扫描结果。
        extensions: 已打开的Skill与MCP扩展。
    """

    composition: ProductActionComposition
    recovery: ProductActionStartupRecoveryReport
    fence: ActionRuntimeFence
    recovery_scan: ActionRecoveryScanReport
    extensions: ProductExtensions = ProductExtensions()

    @property
    def skills(self) -> ProductSkills | None:
        """本次启动冻结的Skill目录与入口；没有可用Skill时为None。"""
        return self.extensions.skills

    @property
    def agent_gateway(self) -> TrustedActionGateway | None:
        """产品Agent入口：把Skill只读工具与MCP工具并入内置Action目录。"""
        builtin = () if self.composition.gateway is None else (self.composition.gateway,)
        gateways = (*builtin, *self.extensions.gateways())
        if len(gateways) <= 1:
            return gateways[0] if gateways else None
        return CompositeAgentActionGateway(*gateways)

    @property
    def report(self) -> ProductActionCapabilityReport:
        """内置Action的能力报告：哪些已验证、哪些被省略及原因。"""
        return self.composition.report

    @property
    def catalog(self) -> ProductActionCatalog:
        """内置Action目录：展示给模型的工具描述与Router注册出自这里。"""
        return self.composition.catalog

    @property
    def gateway(self) -> RouterBackedAgentActionGateway | None:
        """只含内置Action的Gateway，不含扩展；没有任何已验证能力时为None。"""
        return self.composition.gateway

    @property
    def approval_responder(self) -> ApprovalResponder | None:
        """本机沙箱内命令的系统自动批准；没有沙箱命令工具时为None。"""
        return self.composition.approval_responder


@dataclass(frozen=True, slots=True)
class _ProductActionDependencies:
    """一次产品启动内共享且按逆序关闭的Action基础设施。"""

    plans: SQLiteExecutionPlanStore
    audit: SQLiteActionAuditStore
    fence: ActionRuntimeFence
    transactions: SQLiteWorkspaceTransactionStore
    leases: WorkspaceLeaseStore
    supervisor: ProcessSupervisor | None
    probe_cache: dict[str, ProductProcessProfileProbeResult]
    native_probe_cache: dict[str, NativeProcessProfileProbeResult]


def _process_supervisor(
    state_root: Path, output_redaction: OutputRedactionSource | None = None
) -> ProcessSupervisor:
    """选择当前平台唯一受支持的Process Owner，不提供Host降级执行路径。

    这个Supervisor贯穿一次产品启动、连续执行命令，所以在POSIX上保有待命Owner（ADR 0168 D6）；
    Windows每条命令现场启动Owner。
    """

    if os.name == "nt":
        return WindowsProcessSupervisor(
            state_root / "process-owner", output_redaction=output_redaction
        )
    return PosixProcessSupervisor(
        state_root / "process-owner", output_redaction=output_redaction, standby_owner=True
    )


def _probe_process_profiles(
    profiles: tuple[ProductProcessProfile, ...],
    supervisor: ProcessSupervisor,
    secrets: SecretProvider,
    snapshot_root: Path,
) -> tuple[ProductProcessProfileProbeResult, ...]:
    """逐个探测容器Profile；会调用容器引擎的命令行，因此由调用方放到工作线程里运行。"""
    return tuple(
        probe_product_process_profile(profile, supervisor, secrets, snapshot_root=snapshot_root)
        for profile in profiles
    )


def _route_execute_timeout(*configs: ProductActionConfigV1) -> float:
    """Route期限覆盖固定Process期限及Owner清理余量，避免上层提前误判效果。"""

    return float(
        max(
            (
                300,
                *(
                    profile.timeout_seconds + 30
                    for config in configs
                    for profile in config.process_profiles
                ),
                *(
                    profile.timeout_seconds + 30
                    for config in configs
                    for profile in config.native_process_profiles
                ),
            )
        )
    )


@asynccontextmanager
async def _open_action_dependencies(
    state_root: Path,
    secrets: SecretProvider,
    *configs: ProductActionConfigV1,
    output_redaction: OutputRedactionSource | None = None,
    workspace_root: Path | None = None,
) -> AsyncIterator[_ProductActionDependencies]:
    """在单Owner窗口内打开Store、Process Supervisor并冻结Profile探测。"""

    async with AsyncExitStack() as resources:
        transactions = resources.enter_context(
            SQLiteWorkspaceTransactionStore(state_root / "workspace-transactions")
        )
        history_reader = WorkspaceBlobReader(transactions.blob, transactions.controlled_blob)
        plans = resources.enter_context(
            SQLiteExecutionPlanStore(state_root / "execution-plans.db", read_blob=history_reader)
        )
        audit = resources.enter_context(
            SQLiteActionAuditStore(
                state_root / "action-audit.db",
                require_runtime_owner=True,
                read_blob=history_reader,
            )
        )
        fence = resources.enter_context(audit.runtime_owner())
        leases = resources.enter_context(WorkspaceLeaseStore(state_root / "workspace-leases.db"))
        process_profiles = {
            profile.profile_sha256: profile
            for config in configs
            for profile in config.process_profiles
        }
        native_profiles = {
            profile.profile_sha256: profile
            for config in configs
            for profile in config.native_process_profiles
        }
        supervisor: ProcessSupervisor | None = None
        probe_cache: dict[str, ProductProcessProfileProbeResult] = {}
        native_probe_cache: dict[str, NativeProcessProfileProbeResult] = {}
        if process_profiles or native_profiles:
            supervisor = await resources.enter_async_context(
                _process_supervisor(state_root, output_redaction)
            )
        if supervisor is not None and process_profiles:
            profiles = tuple(process_profiles.values())
            results = await asyncio.to_thread(
                _probe_process_profiles,
                profiles,
                supervisor,
                secrets,
                state_root / "workspace-snapshots",
            )
            probe_cache = dict(zip(process_profiles, results, strict=True))
        native_probe_cache = {
            digest: probe_native_process_profile(
                profile,
                supervisor,
                environ=os.environ,
                site=(
                    NativeSandboxSite(workspace_root=workspace_root, state_root=state_root)
                    if workspace_root is not None
                    else None
                ),
            )
            for digest, profile in native_profiles.items()
        }
        yield _ProductActionDependencies(
            plans,
            audit,
            fence,
            transactions,
            leases,
            supervisor,
            probe_cache,
            native_probe_cache,
        )


def _product_router(
    environment: FixedProductActionEnvironment,
    dependencies: _ProductActionDependencies,
    *configs: ProductActionConfigV1,
) -> TrustedActionRouter:
    """同一Owner窗口复用唯一CAS和Store，恢复与候选目录不创建替代历史端口。"""
    return TrustedActionRouter(
        plans=dependencies.plans,
        audit=dependencies.audit,
        workspace_root=environment.workspace_root,
        snapshot_ports=WorkspaceSnapshotPorts(
            dependencies.transactions.put_blob,
            dependencies.transactions.blob,
            dependencies.transactions.controlled_blob,
        ),
        execute_timeout_seconds=_route_execute_timeout(*configs),
    )


@asynccontextmanager
async def open_default_product_action_runtime(
    state_root: Path,
    workspace_root: Path,
    artifacts: SQLiteArtifactStore,
    secrets: SecretProvider,
    action_config: ProductActionConfigV1,
    *,
    artifact_workspace_scope: str,
    recovery_config: ProductActionConfigV1 | None = None,
    output_redaction: OutputRedactionSource | None = None,
    root_owner: ProductStateOwner | None = None,
    patch_contract: WorkspacePatchContract = "standard",
    extensions: ProductExtensionSources = NO_EXTENSIONS,
) -> AsyncIterator[ProductActionRuntimeOwner]:
    """持有全部Action资源，先初始化Session并结算旧Route，再发布候选目录。

    顺序：取得产品状态锁（或借用调用方的）；打开各Store与Process Owner，探测全部Profile；用恢复
    配置装配Router并做跨库恢复扫描；结算在途的产品Route——中断的收敛为未知，未知的逐个对账，
    不重新执行任何效果；恢复配置与候选配置不同时另建候选Router，并确认在途Route的Binding仍然
    注册；最后打开扩展。退出上下文时按相反顺序关闭全部资源。

    Args:
        state_root: 产品状态目录，各Store与Process Owner的数据都在其下。
        workspace_root: 固定的工作区根。
        artifacts: Artifact库（连同它的会话库）；由调用方持有，这里只初始化会话库。
        secrets: 解析Profile凭据的Secret Provider。
        action_config: 本次启动要用的（候选）Action配置。
        artifact_workspace_scope: 审批Diff与命令输出Artifact所属的工作区范围。
        recovery_config: 上一次活动的Action配置，用来结算它留下的在途Route；None表示同候选配置。
        output_redaction: 命令输出落盘前要遮蔽的值的来源，交给Process Owner。
        root_owner: 调用方已持有的产品状态Owner；None时这里自己取锁。
        patch_contract: 工作区Patch工具参数合同的形态。
        extensions: 启动前确定的Skill与MCP来源。

    Raises:
        KernelError: `action_runtime_busy`或`action_runtime_owner_unavailable`，取不到状态锁；
            `product_state_restore_pending`，状态目录有未决的恢复；
            `product_action_recovery_integrity`，扫描发现计划不一致、会话引用缺失或孤儿Process；
            `product_action_recovery_binding_unavailable`，在途Route的Binding没有注册；
            `product_action_recovery_incomplete`，结算后仍有效果未知的Route；
            以及各Store、Profile探测与目录装配的错误。
    """

    with product_action_runtime_lock(state_root, root_owner=root_owner):
        # 独立宿主的Session可能尚未初始化；必须在全状态Owner内准备恢复所需索引。
        await artifacts.session.initialize()
        checked_config, checked_recovery = _validated_action_configs(action_config, recovery_config)
        dependency_environments = (
            TaskDependencyEnvironments(state_root, workspace_root)
            if any(
                profile.persistent_dependencies
                for config in (checked_config, checked_recovery)
                for profile in config.process_profiles
            )
            else None
        )
        environment = build_fixed_product_action_environment(workspace_root)
        async with (
            _open_action_dependencies(
                state_root,
                secrets,
                checked_recovery,
                checked_config,
                output_redaction=output_redaction,
                workspace_root=workspace_root,
            ) as dependencies,
            AsyncExitStack() as protection,
        ):
            plans = dependencies.plans
            audit = dependencies.audit
            recovery_router = _product_router(
                environment, dependencies, checked_recovery, checked_config
            )
            recovery_composition = build_product_action_composition(
                checked_recovery,
                environment,
                recovery_router,
                dependencies.transactions,
                dependencies.leases,
                artifacts,
                artifact_workspace_scope=artifact_workspace_scope,
                process_probes=_select_probes(checked_recovery, dependencies.probe_cache),
                native_probes=_select_native_probes(
                    checked_recovery, dependencies.native_probe_cache
                ),
                secrets=secrets,
                patch_contract=patch_contract,
                dependency_environments=dependency_environments,
            )
            protection.callback(_close_composition, recovery_composition)
            recovery_scan = await scan_product_action_recovery(
                plans=plans,
                audit=audit,
                sessions=artifacts.session,
                artifacts=artifacts,
                supervisor=dependencies.supervisor,
                fence=dependencies.fence,
            )
            if (
                recovery_scan.invalid_execution_plans
                or recovery_scan.session_orphan_references
                or recovery_scan.process_orphan_leases
            ):
                raise KernelError(
                    "product_action_recovery_integrity",
                    "Product Action跨Store恢复扫描发现不可修复引用",
                )
            recovery_report = await _recover_product_actions(
                recovery_router,
                audit,
                candidate_config_sha256=checked_config.config_sha256,
                recovery_config_sha256=checked_recovery.config_sha256,
            )
            active_router = recovery_router
            if checked_recovery == checked_config:
                composition = recovery_composition
            else:
                candidate_router = _product_router(environment, dependencies, checked_config)
                active_router = candidate_router
                composition = build_product_action_composition(
                    checked_config,
                    environment,
                    candidate_router,
                    dependencies.transactions,
                    dependencies.leases,
                    artifacts,
                    artifact_workspace_scope=artifact_workspace_scope,
                    process_probes=_select_probes(checked_config, dependencies.probe_cache),
                    native_probes=_select_native_probes(
                        checked_config, dependencies.native_probe_cache
                    ),
                    secrets=secrets,
                    patch_contract=patch_contract,
                    dependency_environments=dependency_environments,
                )
                protection.callback(_close_composition, composition)
                _verify_active_product_bindings(candidate_router, audit)
            opened = await protection.enter_async_context(
                open_product_extensions(active_router, environment, workspace_root, extensions)
            )
            yield ProductActionRuntimeOwner(
                composition,
                recovery_report,
                dependencies.fence,
                recovery_scan,
                opened,
            )


def _validated_action_configs(
    action_config: ProductActionConfigV1,
    recovery_config: ProductActionConfigV1 | None,
) -> tuple[ProductActionConfigV1, ProductActionConfigV1]:
    """独立校验候选与恢复配置，保持组合根只负责Owner资源装配顺序。"""
    checked = ProductActionConfigV1.model_validate_json(
        action_config.model_dump_json(warnings="error")
    )
    recovery = ProductActionConfigV1.model_validate_json(
        (recovery_config or checked).model_dump_json(warnings="error")
    )
    return checked, recovery


def _close_composition(composition: ProductActionComposition) -> None:
    """启动故障及Owner正常退出都回收组合拥有的Secret作用域。"""
    if composition.gateway is not None:
        composition.gateway.close()


def _select_probes(
    config: ProductActionConfigV1,
    cache: dict[str, ProductProcessProfileProbeResult],
) -> tuple[ProductProcessProfileProbeResult, ...]:
    """按配置里的顺序取出各容器Profile的探测结果；探测按Profile摘要缓存，两份配置共用。"""
    return tuple(cache[profile.profile_sha256] for profile in config.process_profiles)


def _select_native_probes(
    config: ProductActionConfigV1,
    cache: dict[str, NativeProcessProfileProbeResult],
) -> tuple[NativeProcessProfileProbeResult, ...]:
    return tuple(cache[profile.profile_sha256] for profile in config.native_process_profiles)


def _product_routes(audit: SQLiteActionAuditStore) -> tuple[ActionRouteSnapshot, ...]:
    """Audit里尚未终结的Route中属于产品内置Action的那些；扩展的Route不在启动时结算。"""
    return tuple(
        route
        for route in audit.active()
        if route.plan.binding.source == "builtin"
        and route.plan.binding.source_id == _PRODUCT_ACTION_SOURCE
    )


def _verify_active_product_bindings(
    router: TrustedActionRouter,
    audit: SQLiteActionAuditStore,
) -> None:
    """每条在途的产品Route，其原始Binding必须原样注册在Router里，否则无法安全地结算它。

    不满足时报`product_action_recovery_binding_unavailable`（例如新配置删掉或改动了对应Profile）。
    """
    registered = {
        (binding.source, binding.source_id, binding.tool): binding for binding in router.bindings()
    }
    for route in _product_routes(audit):
        binding = route.plan.binding
        if registered.get((binding.source, binding.source_id, binding.tool)) != binding:
            raise KernelError(
                "product_action_recovery_binding_unavailable",
                "在途Product Action缺少原始可信Binding",
            )


async def _recover_product_actions(
    router: TrustedActionRouter,
    audit: SQLiteActionAuditStore,
    *,
    candidate_config_sha256: str,
    recovery_config_sha256: str,
) -> ProductActionStartupRecoveryReport:
    """在协议开放前只核对产品Route；任何未知效果都不会重新执行。"""

    initial = _product_routes(audit)
    _verify_active_product_bindings(router, audit)
    interrupted = tuple(route for route in initial if route.state in {"running", "reconciling"})
    for route in interrupted:
        router.recover_interrupted_plan(route.plan.execution.plan_id)
    unknown = tuple(route for route in _product_routes(audit) if route.state == "unknown")
    outcomes: list[ActionExecutionOutcome] = []
    for route in unknown:
        outcomes.append(await router.reconcile(route.plan.execution.plan_id))
    remaining = _product_routes(audit)
    unresolved = sum(item.state in {"running", "unknown", "reconciling"} for item in remaining)
    pending = sum(item.state == "pending_approval" for item in remaining)
    ready = sum(item.state == "ready" for item in remaining)
    candidate = ProductActionStartupRecoveryReport.model_construct(
        _fields_set=None,
        candidate_config_sha256=candidate_config_sha256,
        recovery_config_sha256=recovery_config_sha256,
        scanned_routes=len(initial),
        interrupted_routes=len(interrupted),
        reconciled_routes=len(outcomes),
        succeeded_routes=sum(item.kind == "succeeded" for item in outcomes),
        failed_routes=sum(item.kind == "failed" for item in outcomes),
        manual_intervention_routes=sum(item.kind == "manual_intervention" for item in outcomes),
        unresolved_routes=sum(item.kind == "unknown" for item in outcomes),
        pending_approval_routes=pending,
        ready_routes=ready,
        created_at=utc_now(),
        report_sha256="0" * 64,
    )
    report = ProductActionStartupRecoveryReport(
        **candidate.model_dump(exclude={"report_sha256"}),
        report_sha256=product_action_startup_recovery_report_digest(candidate),
    )
    if unresolved or report.unresolved_routes:
        raise KernelError(
            "product_action_recovery_incomplete", "Product Action启动恢复仍有未知效果"
        )
    return report
