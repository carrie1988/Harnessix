"""默认产品Trusted Action Store、Process Owner与能力组合的统一生命周期。"""

from __future__ import annotations

import asyncio
import os
from collections import Counter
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
from harnessix.product_actions.action_catalog import ProductActionCatalog
from harnessix.product_actions.action_composition import (
    FixedProductActionEnvironment,
    ProductActionComposition,
    build_fixed_product_action_environment,
    build_product_action_composition,
)
from harnessix.product_actions.action_owner import product_action_runtime_lock
from harnessix.product_actions.action_recovery import scan_product_action_recovery
from harnessix.product_actions.extension_composition import (
    NO_EXTENSIONS,
    ProductExtensions,
    ProductExtensionSources,
    open_product_extensions,
)
from harnessix.product_actions.native_process import (
    NativeProcessProfileProbeResult,
    probe_native_process_profile,
)
from harnessix.product_actions.native_sandbox import NativeSandboxSite
from harnessix.product_actions.process_profile import (
    ProductProcessProfileProbeResult,
    probe_product_process_profile,
)
from harnessix.product_actions.skill_composition import ProductSkills
from harnessix.product_actions.task_dependencies import TaskDependencyEnvironments
from harnessix.product_config.action_contracts import (
    ProductActionCapabilityReport,
    ProductActionConfigV1,
    ProductActionStartupRecoveryReport,
    ProductNativeProcessProfile,
    ProductProcessProfile,
    product_action_startup_recovery_report_digest,
)
from harnessix.product_state.state_owner.owner import ProductStateOwner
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
        """产品Agent的受管层入口：把MCP工具并入内置Action目录（Skill工具在直接层，ADR 0210）。"""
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
    """一次产品启动内共享且按逆序关闭的Action基础设施。

    由`_open_action_dependencies`创建并在它退出时关闭；恢复配置与候选配置的Router、组合
    共用同一个实例。

    Attributes:
        plans: 执行计划库（`<状态目录>/execution-plans.db`）。
        audit: Action审计库（`<状态目录>/action-audit.db`），要求Runtime所有权。
        fence: 本次启动在审计库上取得的Action Runtime所有权。
        transactions: Workspace事务库（`<状态目录>/workspace-transactions`），同时提供内容寻址
            的Blob读写。
        leases: Workspace Lease库（`<状态目录>/workspace-leases.db`）。
        supervisor: 当前平台的Process Owner；两份配置都没有任何命令Profile时为`None`。
        probe_cache: 容器Profile摘要到探测结果；没有容器Profile时为空。
        native_probe_cache: 原生Profile摘要到探测结果；没有原生Profile时为空。
    """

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

    Args:
        state_root: 产品状态目录；Owner的数据放在其下的`process-owner`。
        output_redaction: 命令输出落盘前要遮蔽的值的来源；`None`表示不遮蔽。

    Returns:
        Windows上是`WindowsProcessSupervisor`，其他平台是带待命Owner的`PosixProcessSupervisor`；
        尚未进入上下文。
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
    """逐个探测容器Profile；会调用容器引擎的命令行，因此由调用方放到工作线程里运行。

    Args:
        profiles: 要探测的容器Profile。
        supervisor: 本次启动的Process Owner。
        secrets: 核对凭据版本的Secret Provider。
        snapshot_root: 快照模式Profile的宿主快照目录。

    Returns:
        与`profiles`同序的探测结果；探测失败不抛出，体现在结果的原因码里。
    """
    return tuple(
        probe_product_process_profile(profile, supervisor, secrets, snapshot_root=snapshot_root)
        for profile in profiles
    )


def _route_execute_timeout(*configs: ProductActionConfigV1) -> float:
    """Route期限覆盖固定Process期限及Owner清理余量，避免上层提前误判效果。

    公式：期限 = max(300, 每个命令Profile的`timeout_seconds` + 30)，单位秒；30 秒是留给
    Process Owner结束并清理进程的余量，没有任何命令Profile时取 300 秒。

    Args:
        *configs: 本次启动涉及的Action配置（恢复配置与候选配置），两份的Profile都计入。

    Returns:
        Router等待一次执行的期限，单位秒。
    """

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
    """在单Owner窗口内打开Store、Process Supervisor并冻结Profile探测。

    步骤（资源都登记在同一个`AsyncExitStack`里，退出或任一步失败时按相反顺序关闭）：
    1. 依次打开Workspace事务库、执行计划库、Action审计库，取得审计库的Runtime所有权，打开
       Workspace Lease库；
    2. 按Profile摘要合并各份配置里的容器Profile与原生Profile（同一摘要只探测一次）；
    3. 只要有任何Profile就打开当前平台的Process Supervisor；
    4. 在工作线程里探测全部容器Profile（会调用容器引擎命令行）；在当前线程探测全部原生Profile；
    5. 交出这些资源与按摘要索引的探测结果。

    Args:
        state_root: 产品状态目录，各库文件与Process Owner数据都在其下。
        secrets: 探测容器Profile时核对凭据版本的Secret Provider。
        *configs: 本次启动涉及的Action配置（恢复配置在前，候选配置在后）。
        output_redaction: 交给Process Owner的输出遮蔽来源；`None`表示不遮蔽。
        workspace_root: 工作区根，原生沙箱需要；`None`表示原生Profile没有沙箱站点。

    Yields:
        本次启动共享的Action基础设施；上下文退出时按打开的相反顺序关闭。

    Raises:
        KernelError: 各库打开失败、Runtime所有权取不到，或Process Owner启动失败时由对应组件
            抛出；Profile探测失败不抛出，体现在探测结果里。
    """

    async with AsyncExitStack() as resources:
        # 第 1 步：各库与审计库的Runtime所有权。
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
        # 第 2 步：按Profile摘要合并两份配置的Profile。
        process_profiles = _container_profiles_by_digest(configs)
        native_profiles = _native_profiles_by_digest(configs)
        # 第 3、4 步：有命令Profile才打开Process Owner并探测；没有时两者分别保持`None`与空。
        supervisor: ProcessSupervisor | None = None
        probe_cache: dict[str, ProductProcessProfileProbeResult] = {}
        if process_profiles or native_profiles:
            supervisor = await resources.enter_async_context(
                _process_supervisor(state_root, output_redaction)
            )
        if supervisor is not None and process_profiles:
            probe_cache = await _probe_container_profiles_in_thread(
                process_profiles, supervisor, secrets, state_root
            )
        native_probe_cache = _probe_native_profiles(
            native_profiles, supervisor, state_root, workspace_root
        )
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


def _container_profiles_by_digest(
    configs: tuple[ProductActionConfigV1, ...],
) -> dict[str, ProductProcessProfile]:
    """合并各份配置里的容器Profile，按Profile摘要去重，摘要相同的Profile只探测一次。

    Args:
        configs: 本次启动涉及的Action配置。

    Returns:
        Profile摘要到容器Profile的字典，按首次出现的顺序排列。
    """
    return {
        profile.profile_sha256: profile for config in configs for profile in config.process_profiles
    }


def _native_profiles_by_digest(
    configs: tuple[ProductActionConfigV1, ...],
) -> dict[str, ProductNativeProcessProfile]:
    """合并各份配置里的原生Profile，按Profile摘要去重，摘要相同的Profile只探测一次。

    Args:
        configs: 本次启动涉及的Action配置。

    Returns:
        Profile摘要到原生Profile的字典，按首次出现的顺序排列。
    """
    return {
        profile.profile_sha256: profile
        for config in configs
        for profile in config.native_process_profiles
    }


async def _probe_container_profiles_in_thread(
    profiles: dict[str, ProductProcessProfile],
    supervisor: ProcessSupervisor,
    secrets: SecretProvider,
    state_root: Path,
) -> dict[str, ProductProcessProfileProbeResult]:
    """在工作线程里逐个探测容器Profile，返回按Profile摘要索引的结果。

    探测会运行容器引擎命令行并等待它结束，放到工作线程里不阻塞事件循环。快照模式Profile的
    宿主快照目录是`<state_root>/workspace-snapshots`。

    Args:
        profiles: Profile摘要到容器Profile。
        supervisor: 本次启动的Process Owner。
        secrets: 核对凭据版本的Secret Provider。
        state_root: 产品状态目录。

    Returns:
        Profile摘要到探测结果，键与`profiles`相同。
    """
    results = await asyncio.to_thread(
        _probe_process_profiles,
        tuple(profiles.values()),
        supervisor,
        secrets,
        state_root / "workspace-snapshots",
    )
    return dict(zip(profiles, results, strict=True))


def _probe_native_profiles(
    profiles: dict[str, ProductNativeProcessProfile],
    supervisor: ProcessSupervisor | None,
    state_root: Path,
    workspace_root: Path | None,
) -> dict[str, NativeProcessProfileProbeResult]:
    """逐个探测原生Profile，返回按Profile摘要索引的结果。

    给出`workspace_root`时，每个Profile都拿到一个原生沙箱站点（工作区根与状态目录）；没有时
    站点为`None`。探测读取当前进程的环境变量（`os.environ`）。

    Args:
        profiles: Profile摘要到原生Profile；为空时直接返回空字典。
        supervisor: 本次启动的Process Owner；有原生Profile时调用方保证不为`None`。
        state_root: 产品状态目录。
        workspace_root: 工作区根；`None`表示没有沙箱站点。

    Returns:
        Profile摘要到探测结果，键与`profiles`相同。
    """
    return {
        digest: probe_native_process_profile(
            profile,
            supervisor,
            environ=os.environ,
            site=_native_sandbox_site(state_root, workspace_root),
        )
        for digest, profile in profiles.items()
    }


def _native_sandbox_site(state_root: Path, workspace_root: Path | None) -> NativeSandboxSite | None:
    """原生沙箱需要的宿主位置；不知道工作区根时返回`None`。

    Args:
        state_root: 产品状态目录。
        workspace_root: 工作区根；`None`表示不知道工作区根。

    Returns:
        由两者组成的沙箱站点；`workspace_root`为`None`时返回`None`。
    """
    if workspace_root is None:
        return None
    return NativeSandboxSite(workspace_root=workspace_root, state_root=state_root)


def _product_router(
    environment: FixedProductActionEnvironment,
    dependencies: _ProductActionDependencies,
    *configs: ProductActionConfigV1,
) -> TrustedActionRouter:
    """同一Owner窗口复用唯一CAS和Store，恢复与候选目录不创建替代历史端口。

    Args:
        environment: 固定的产品Action环境，提供工作区根。
        dependencies: 本次启动共享的Action基础设施。
        *configs: 决定执行期限的Action配置（见`_route_execute_timeout`）。

    Returns:
        新建的Router，尚未注册任何定义。
    """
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

    Yields:
        本次启动的Action运行时视图；底层资源在上下文退出时关闭。

    Raises:
        KernelError: `action_runtime_busy`或`action_runtime_owner_unavailable`，取不到状态锁；
            `product_state_restore_pending`，状态目录有未决的恢复；
            `product_action_recovery_integrity`，扫描发现计划不一致、会话引用缺失或孤儿Process；
            `product_action_recovery_binding_unavailable`，在途Route的Binding没有注册；
            `product_action_recovery_incomplete`，结算后仍有效果未知的Route；
            以及各Store、Profile探测与目录装配的错误。
    """

    # 状态锁在整个上下文期间持有：同一状态目录同时只有一个Action Runtime。
    with product_action_runtime_lock(state_root, root_owner=root_owner):
        # 独立宿主的Session可能尚未初始化；必须在全状态Owner内准备恢复所需索引。
        await artifacts.session.initialize()
        # 校验两份配置，并按需准备持久依赖目录的管理对象与固定Action环境。
        checked_config, checked_recovery = _validated_action_configs(action_config, recovery_config)
        dependency_environments = _task_dependency_environments(
            state_root, workspace_root, checked_config, checked_recovery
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
            # `protection`登记组合与扩展的关闭；按`async with`的相反顺序，它先于基础设施退出。
            inputs = _CompositionInputs(
                environment=environment,
                dependencies=dependencies,
                artifacts=artifacts,
                artifact_workspace_scope=artifact_workspace_scope,
                secrets=secrets,
                patch_contract=patch_contract,
                dependency_environments=dependency_environments,
            )
            # 先用恢复配置结算在途Route，再切换到候选配置，最后打开扩展。
            recovery = await _recover_with_previous_config(
                checked_recovery, checked_config, inputs, protection
            )
            active_router, composition = _activate_candidate_config(
                recovery, checked_recovery, checked_config, inputs, protection
            )
            opened = await protection.enter_async_context(
                open_product_extensions(active_router, environment, workspace_root, extensions)
            )
            yield ProductActionRuntimeOwner(
                composition,
                recovery.report,
                dependencies.fence,
                recovery.scan,
                opened,
            )


@dataclass(frozen=True, slots=True)
class _CompositionInputs:
    """一次启动内装配Action组合时，恢复配置与候选配置共用的输入。

    Attributes:
        environment: 固定的产品Action环境（工作区根、平台、能力与沙箱绑定）。
        dependencies: 本次启动共享的Action基础设施。
        artifacts: Artifact库，用于审批Diff与命令输出的归档。
        artifact_workspace_scope: 归档Artifact所属的工作区范围标识。
        secrets: 解析Profile凭据的Secret Provider。
        patch_contract: 工作区Patch工具参数合同的形态。
        dependency_environments: 持久依赖目录的管理对象；没有Profile开启持久依赖时为`None`。
    """

    environment: FixedProductActionEnvironment
    dependencies: _ProductActionDependencies
    artifacts: SQLiteArtifactStore
    artifact_workspace_scope: str
    secrets: SecretProvider
    patch_contract: WorkspacePatchContract
    dependency_environments: TaskDependencyEnvironments | None


@dataclass(frozen=True, slots=True)
class _StartupRecovery:
    """用恢复配置完成的启动恢复：恢复Router与组合、跨库扫描结果和在途Route的结算报告。

    Attributes:
        router: 按恢复配置注册了定义的Router。
        composition: 按恢复配置装配的能力报告、目录与Gateway。
        scan: 结算之前的跨库完整性扫描结果。
        report: 在途产品Route的结算汇总。
    """

    router: TrustedActionRouter
    composition: ProductActionComposition
    scan: ActionRecoveryScanReport
    report: ProductActionStartupRecoveryReport


async def _recover_with_previous_config(
    recovery_config: ProductActionConfigV1,
    candidate_config: ProductActionConfigV1,
    inputs: _CompositionInputs,
    protection: AsyncExitStack,
) -> _StartupRecovery:
    """用上一次活动的Action配置装配Router与组合，做跨库恢复扫描，再结算在途的产品Route。

    恢复Router的执行期限按两份配置一起计算（见`_route_execute_timeout`）。组合装配完成后立即把
    它的关闭登记到`protection`，之后任何一步失败都会释放组合持有的凭据作用域。

    流程：
    1. 以恢复配置（期限按两份配置计算）建Router并装配组合，组合的关闭登记到`protection`；
    2. 做跨库恢复扫描，发现无法修复的引用时抛错；
    3. 结算在途的产品Route（见`_recover_product_actions`）。

    Args:
        recovery_config: 上一次活动的Action配置。
        candidate_config: 本次启动要激活的Action配置，只用于计算执行期限与写入报告。
        inputs: 两份配置共用的装配输入。
        protection: 登记组合关闭回调的退出栈。

    Returns:
        恢复Router、恢复组合、扫描结果与结算报告。

    Raises:
        KernelError: `product_action_recovery_integrity`，扫描发现无法修复的引用；以及
            `_recover_product_actions`抛出的错误。
    """
    dependencies = inputs.dependencies
    router = _product_router(inputs.environment, dependencies, recovery_config, candidate_config)
    composition = _build_composition(recovery_config, router, inputs)
    protection.callback(_close_composition, composition)
    scan = await scan_product_action_recovery(
        plans=dependencies.plans,
        audit=dependencies.audit,
        sessions=inputs.artifacts.session,
        artifacts=inputs.artifacts,
        supervisor=dependencies.supervisor,
        fence=dependencies.fence,
    )
    _require_recoverable_scan(scan)
    report = await _recover_product_actions(
        router,
        dependencies.audit,
        candidate_config_sha256=candidate_config.config_sha256,
        recovery_config_sha256=recovery_config.config_sha256,
    )
    return _StartupRecovery(router, composition, scan, report)


def _activate_candidate_config(
    recovery: _StartupRecovery,
    recovery_config: ProductActionConfigV1,
    candidate_config: ProductActionConfigV1,
    inputs: _CompositionInputs,
    protection: AsyncExitStack,
) -> tuple[TrustedActionRouter, ProductActionComposition]:
    """返回本次启动对外使用的Router与组合。

    候选配置与恢复配置相同时沿用恢复Router与组合。不同时另建候选Router与组合（关闭登记到
    `protection`），并要求每条在途产品Route的原始Binding仍注册在候选Router里，否则抛出
    `product_action_recovery_binding_unavailable`。

    Args:
        recovery: 用恢复配置完成的启动恢复。
        recovery_config: 上一次活动的Action配置。
        candidate_config: 本次启动要激活的Action配置。
        inputs: 两份配置共用的装配输入。
        protection: 登记候选组合关闭回调的退出栈。

    Returns:
        （本次启动对外使用的Router，对应的组合）。

    Raises:
        KernelError: `product_action_recovery_binding_unavailable`，见上；以及组合装配的错误。
    """
    if recovery_config == candidate_config:
        return recovery.router, recovery.composition
    router = _product_router(inputs.environment, inputs.dependencies, candidate_config)
    composition = _build_composition(candidate_config, router, inputs)
    protection.callback(_close_composition, composition)
    _verify_active_product_bindings(router, inputs.dependencies.audit)
    return router, composition


def _build_composition(
    config: ProductActionConfigV1, router: TrustedActionRouter, inputs: _CompositionInputs
) -> ProductActionComposition:
    """按`config`装配能力报告、目录与Gateway，并把已验证的定义注册进`router`。

    探测结果取自本次启动冻结的探测缓存，按`config`里Profile的顺序排列。

    Args:
        config: 要装配的Action配置。
        router: 注册目标Router。
        inputs: 两份配置共用的装配输入。

    Returns:
        装配好的组合（能力报告、目录、Gateway与输出发布器）。

    Raises:
        KernelError: 目录核对或注册失败（见`build_product_action_composition`）。
    """
    dependencies = inputs.dependencies
    return build_product_action_composition(
        config,
        inputs.environment,
        router,
        dependencies.transactions,
        dependencies.leases,
        inputs.artifacts,
        artifact_workspace_scope=inputs.artifact_workspace_scope,
        process_probes=_select_probes(config, dependencies.probe_cache),
        native_probes=_select_native_probes(config, dependencies.native_probe_cache),
        secrets=inputs.secrets,
        patch_contract=inputs.patch_contract,
        dependency_environments=inputs.dependency_environments,
    )


def _task_dependency_environments(
    state_root: Path,
    workspace_root: Path,
    *configs: ProductActionConfigV1,
) -> TaskDependencyEnvironments | None:
    """有任何容器Profile启用持久依赖时，返回任务依赖环境的管理对象；否则返回`None`。

    Args:
        state_root: 产品状态目录。
        workspace_root: 工作区根。
        *configs: 本次启动涉及的Action配置。

    Returns:
        依赖目录的管理对象；没有任何容器Profile开启持久依赖时返回`None`。

    Raises:
        KernelError: `task_dependencies_invalid`，状态目录或工作区不满足要求
            （见`TaskDependencyEnvironments`）。
    """
    has_persistent_dependencies = any(
        profile.persistent_dependencies for config in configs for profile in config.process_profiles
    )
    if not has_persistent_dependencies:
        return None
    return TaskDependencyEnvironments(state_root, workspace_root)


def _require_recoverable_scan(scan: ActionRecoveryScanReport) -> None:
    """要求恢复扫描没有发现无法修复的引用，否则抛出`product_action_recovery_integrity`。

    无法修复的引用有三种：执行计划库里的计划与Route里的不同；会话引用了Audit里没有的Route；
    Process Owner里有孤儿Lease（扫描已对这些Lease对账）。其余计数（补存的计划、没有会话引用的
    Route与Artifact、活动与过期的操作）只记在扫描报告里，本函数不检查。

    Args:
        scan: 跨库恢复扫描结果。

    Raises:
        KernelError: `product_action_recovery_integrity`，见上。
    """
    if scan.invalid_execution_plans or scan.session_orphan_references or scan.process_orphan_leases:
        raise KernelError(
            "product_action_recovery_integrity",
            "Product Action跨Store恢复扫描发现不可修复引用",
        )


def _validated_action_configs(
    action_config: ProductActionConfigV1,
    recovery_config: ProductActionConfigV1 | None,
) -> tuple[ProductActionConfigV1, ProductActionConfigV1]:
    """独立校验候选与恢复配置，保持组合根只负责Owner资源装配顺序。

    两份配置都经JSON往返重新校验，调用方传入的对象不会被直接使用。

    Args:
        action_config: 候选Action配置。
        recovery_config: 恢复配置；`None`表示与候选配置相同。

    Returns:
        （校验后的候选配置，校验后的恢复配置）。

    Raises:
        pydantic.ValidationError: 任一份配置不满足合同。
    """
    checked = ProductActionConfigV1.model_validate_json(
        action_config.model_dump_json(warnings="error")
    )
    recovery = ProductActionConfigV1.model_validate_json(
        (recovery_config or checked).model_dump_json(warnings="error")
    )
    return checked, recovery


def _close_composition(composition: ProductActionComposition) -> None:
    """启动故障及Owner正常退出都回收组合拥有的Secret作用域。

    Args:
        composition: 要关闭的组合；没有Gateway时什么都不做。
    """
    if composition.gateway is not None:
        composition.gateway.close()


def _select_probes(
    config: ProductActionConfigV1,
    cache: dict[str, ProductProcessProfileProbeResult],
) -> tuple[ProductProcessProfileProbeResult, ...]:
    """按配置里的顺序取出各容器Profile的探测结果；探测按Profile摘要缓存，两份配置共用。

    Args:
        config: Action配置。
        cache: 容器Profile摘要到探测结果，必须含有`config`里全部容器Profile。

    Returns:
        与`config.process_profiles`同序的探测结果。
    """
    return tuple(cache[profile.profile_sha256] for profile in config.process_profiles)


def _select_native_probes(
    config: ProductActionConfigV1,
    cache: dict[str, NativeProcessProfileProbeResult],
) -> tuple[NativeProcessProfileProbeResult, ...]:
    """按配置里的顺序取出各原生Profile的探测结果；探测按Profile摘要缓存，两份配置共用。

    Args:
        config: Action配置。
        cache: 原生Profile摘要到探测结果，必须含有`config`里全部原生Profile。

    Returns:
        与`config.native_process_profiles`同序的探测结果。
    """
    return tuple(cache[profile.profile_sha256] for profile in config.native_process_profiles)


def _product_routes(audit: SQLiteActionAuditStore) -> tuple[ActionRouteSnapshot, ...]:
    """Audit里尚未终结的Route中属于产品内置Action的那些；扩展的Route不在启动时结算。

    Args:
        audit: Action审计库。

    Returns:
        来源为`builtin`、来源标识为`harnessix.product`的未终结Route，顺序同`audit.active()`。
    """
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

    Args:
        router: 要核对的Router。
        audit: Action审计库。

    Raises:
        KernelError: `product_action_recovery_binding_unavailable`，见上。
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
    """在协议开放前结算产品内置Action的在途Route；任何效果都不会重新执行。

    步骤：
    1. 取出产品Route，要求每条Route的原始Binding仍注册在`router`里；
    2. 处于`running`或`reconciling`的Route（上次进程退出时中断）由Router标为`unknown`；
    3. 对每条`unknown`的Route逐个调用`router.reconcile`对账；
    4. 重新读取产品Route，统计仍未结算、待批准与就绪的个数，生成带摘要的恢复报告。
    第 4 步之后仍有Route处于`running`、`unknown`或`reconciling`，或某次对账结果仍为`unknown`
    时，抛出`product_action_recovery_incomplete`，启动不会继续。

    Args:
        router: 按恢复配置注册了定义的Router。
        audit: Action审计库。
        candidate_config_sha256: 本次启动要激活的配置摘要，写入报告。
        recovery_config_sha256: 用来结算的配置摘要，写入报告。

    Returns:
        带摘要的启动恢复报告；只有全部Route都已结算才返回。

    Raises:
        KernelError: `product_action_recovery_binding_unavailable`（第 1 步）、
            `product_action_recovery_incomplete`（第 4 步），以及Router对账的错误。
    """

    # 第 1 步：扫描时的产品Route，用于报告的扫描数。
    initial = _product_routes(audit)
    _verify_active_product_bindings(router, audit)
    # 第 2 步：中断的Route收敛为`unknown`。
    interrupted = tuple(route for route in initial if route.state in _INTERRUPTED_ROUTE_STATES)
    for route in interrupted:
        router.recover_interrupted_plan(route.plan.execution.plan_id)
    # 第 3 步：逐个对账，不重新执行。
    outcomes = await _reconcile_unknown_routes(router, audit)
    # 第 4 步：重新读取并统计；`unresolved`是仍未结算的Route数，非 0 时拒绝启动。
    remaining = _product_routes(audit)
    unresolved = sum(item.state in _UNSETTLED_ROUTE_STATES for item in remaining)
    pending = sum(item.state == "pending_approval" for item in remaining)
    ready = sum(item.state == "ready" for item in remaining)
    outcome_counts = Counter(item.kind for item in outcomes)
    candidate = ProductActionStartupRecoveryReport.model_construct(
        _fields_set=None,
        candidate_config_sha256=candidate_config_sha256,
        recovery_config_sha256=recovery_config_sha256,
        scanned_routes=len(initial),
        interrupted_routes=len(interrupted),
        reconciled_routes=len(outcomes),
        succeeded_routes=outcome_counts["succeeded"],
        failed_routes=outcome_counts["failed"],
        manual_intervention_routes=outcome_counts["manual_intervention"],
        unresolved_routes=outcome_counts["unknown"],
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


# 上次进程退出时还在执行或对账中的Route状态；启动恢复先把它们标为`unknown`。
_INTERRUPTED_ROUTE_STATES = frozenset({"running", "reconciling"})
# 尚未结算的Route状态；启动恢复结束后仍有Route处于其中之一时拒绝启动。
_UNSETTLED_ROUTE_STATES = frozenset({"running", "unknown", "reconciling"})


async def _reconcile_unknown_routes(
    router: TrustedActionRouter, audit: SQLiteActionAuditStore
) -> list[ActionExecutionOutcome]:
    """对每条效果未知的产品Route逐个调用`router.reconcile`，按Route顺序返回对账结果。

    一次只对账一条，前一条完成后才开始下一条；某次对账抛出异常时，后面的Route不再对账。

    Args:
        router: 按恢复配置注册了定义的Router。
        audit: Action审计库。

    Returns:
        与状态为`unknown`的产品Route同序的对账结果；没有这样的Route时为空列表。

    Raises:
        KernelError: Router对账抛出的错误，原样传出。
    """
    unknown = tuple(route for route in _product_routes(audit) if route.state == "unknown")
    outcomes: list[ActionExecutionOutcome] = []
    for route in unknown:
        outcomes.append(await router.reconcile(route.plan.execution.plan_id))
    return outcomes
