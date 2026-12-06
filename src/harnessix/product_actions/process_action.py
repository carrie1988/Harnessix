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
from harnessix.execution.contracts import canonical_digest
from harnessix.execution.planner import bind_environment
from harnessix.processes.supervision_contracts import ProcessLease
from harnessix.processes.supervision_planner import build_process_spec
from harnessix.processes.trusted_output import (
    TrustedProcessOutputDocument,
    build_trusted_process_output,
    trusted_process_public_output,
)
from harnessix.product_actions.process_command import (
    RunCommandInput,
    decode_run_command,
)
from harnessix.product_actions.process_profile import (
    VerifiedProductProcessProfile,
    process_executor_id,
)

# 工具合同在`process_tool`；`decode_run_profile`仍从本模块显式导出，评测包按原路径导入它。
from harnessix.product_actions.process_tool import (
    RunProfileInput,
    process_profile_descriptor,
    product_process_binding,
)
from harnessix.product_actions.process_tool import decode_run_profile as decode_run_profile
from harnessix.product_actions.task_dependencies import TaskDependencyEnvironments
from harnessix.product_config.action_contracts import ProductProcessProfile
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

# 命令输出Artifact标识的UUIDv5命名空间：同一计划重复发布得到同一个Artifact标识。
_ACTION_OUTPUT_NAMESPACE = UUID("ee9ec0c4-2584-41d2-a82d-7679d687b20c")
# 把计划里的Workspace标识解析成工作区根；标识不属于本次启动的工作区时抛出。
WorkspaceRootResolver = Callable[[str], Path]


def _decode_arguments(
    profile: ProductProcessProfile,
    arguments: dict[str, JsonValue],
) -> RunProfileInput | RunCommandInput:
    """按Profile的选择器策略选用通用命令或固定检查的解码器。

    Args:
        profile: 工具绑定的Process Profile。
        arguments: 模型给出的或Router持久化后再交回的JSON参数。

    Returns:
        `selector_policy`为`shell_command`时返回`RunCommandInput`，否则返回`RunProfileInput`。

    Raises:
        pydantic.ValidationError: 通用命令参数不符合合同（见`decode_run_command`）。
        ValueError: 参数无法序列化、Profile不匹配，或固定检查参数不符合合同。
    """
    if profile.selector_policy == "shell_command":
        return decode_run_command(profile.profile_id, arguments)
    return decode_run_profile(profile.profile_id, profile.selector_policy, arguments)


def _arguments(
    value: BaseModel,
    owner: VerifiedProductProcessProfile,
) -> RunProfileInput | RunCommandInput:
    """把Router交来的参数模型重新按本Profile的合同解码。

    不信任传入模型的类型：先导出为JSON再按本Profile的合同重新解码，保证执行用的参数与
    Profile的选择器策略一致。

    Args:
        value: Router交来的参数模型（规划时由同一Profile解码得到）。
        owner: 已验证的Process Profile。

    Returns:
        按本Profile合同重新解码得到的参数模型。

    Raises:
        KernelError: `process_profile_arguments_invalid`，重新解码失败（校验错误、值错误或
            类型错误）。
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

    流程：
    1. 按Profile的合同重新解码参数；
    2. 核对规划Context就是该Profile探测得到的那一组；
    3. 核对Context里的外部目录：开启持久依赖时必须是登记过的依赖目录，否则不能有外部目录；
    4. 声明基本资源（进程执行、工作区只读、各凭据）与工作区根的只读请求；
    5. 每个外部依赖目录追加两项资源声明（读、写）与三项Workspace请求（读、写、执行）。
    任一步失败都直接抛出，不产生任何副作用。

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

    Args:
        owner: 已验证的Process Profile，提供探测时记录的能力、沙箱、环境与凭据绑定。
        context: 本次调用的规划Context。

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

    Args:
        owner: 已验证的Process Profile。
        context: 本次调用的规划Context，检查它的`external_roots`。
        dependency_environments: 依赖目录登记处；`None`表示本次启动没有绑定登记处。
        allow_quarantined: 为真时接受已隔离的依赖目录（只有对账路径传真）。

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

    Args:
        owner: 已验证的Process Profile。
        arguments: 已按本Profile合同解码的参数。

    Returns:
        新建的列表，依次是进程执行资源、工作区根只读资源，以及每个凭据绑定一项`secret`使用
        资源（属性记凭据版本）；调用方会继续向列表追加依赖目录资源。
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
    """一个外部依赖目录对应的两项资源声明：读与写，容器内目标都是`/harnessix/deps`。

    Args:
        location: 依赖目录外部根的位置名（`deps_<会话标识>`）。

    Returns:
        两项`external`资源声明，访问权限依次是`read`、`write`。
    """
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
    """一个外部依赖目录对应的三项Workspace资源请求：读、写与执行。

    Args:
        location: 依赖目录外部根的位置名（`deps_<会话标识>`）。

    Returns:
        三项Workspace资源请求，路径都是该外部根的`.`，访问权限依次是`read`、`write`、`execute`。
    """
    return [
        WorkspaceResourceRequest(location=location, path=".", access=cast(ResourceAccess, access))
        for access in ("read", "write", "execute")
    ]


def _process_execution(
    owner: VerifiedProductProcessProfile,
    route: ActionRoutePlan,
    arguments: RunProfileInput | RunCommandInput,
) -> ContainerExecutionSpec:
    """由固定Profile和批准参数确定性派生Container执行合同。

    argv是Profile的程序与固定参数，再追加模型参数：通用命令追加`cmd`一项，固定检查追加
    全部选择器。进程以argv方式启动、管道输出、标准输入关闭、前台运行，超时与输出上限取自
    Profile，进程标识是计划标识，同一计划总是得到同一份合同。

    Args:
        owner: 已验证的Process Profile，提供沙箱Profile摘要与Owner能力摘要。
        route: 已批准的Action Route，提供计划标识。
        arguments: 已按本Profile合同解码的参数。

    Returns:
        交给Process Owner运行的Container执行合同。
    """

    profile = owner.profile
    # 模型提供的argv尾部：通用命令只有`cmd`一项，固定检查是全部选择器（可以为空）。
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


def _expected_process_resources(
    owner: VerifiedProductProcessProfile,
    workspace_root: WorkspaceRootResolver,
    route: ActionRoutePlan,
    arguments: RunProfileInput | RunCommandInput,
    dependency_environments: TaskDependencyEnvironments | None,
    *,
    allow_quarantined: bool,
) -> tuple[
    tuple[CanonicalActionResource, ...],
    Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None,
]:
    """按本Profile当前的证明，为Route重新推导这次调用应有的资源声明，并还原依赖目录。

    流程：
    1. Profile开启持久依赖时，从Route还原依赖目录（没有登记处时抛错）；
    2. 以Profile探测得到的沙箱、能力、环境与凭据重建规划Context，重新推导资源声明；进程资源的
       属性因此带上当前的Profile摘要、镜像证明摘要与Owner能力摘要。
    只读，不运行命令。

    Args:
        owner: 已验证的Process Profile。
        workspace_root: 把Route里的Workspace标识解析成工作区根。
        route: 待核对的Action Route。
        arguments: 已按本Profile合同解码的参数。
        dependency_environments: 依赖目录登记处；`None`表示本次启动没有绑定登记处。
        allow_quarantined: 为真时接受已隔离的依赖目录（只有对账路径传真）。

    Returns:
        （按（类型、访问、标识摘要、属性摘要）排序的资源声明，依赖目录映射）；Profile未开启
        持久依赖时依赖目录映射为`None`。

    Raises:
        KernelError: `task_dependencies_unavailable`，需要依赖目录却没有登记处；以及
            `resolve_run_profile`、依赖目录还原与`workspace_root`抛出的错误。
    """
    # 依赖目录映射；Profile未开启持久依赖时保持`None`，规划Context里也不带外部目录。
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
    return expected, external_roots


def _process_route_matches_attestation(
    owner: VerifiedProductProcessProfile,
    route: ActionRoutePlan,
    expected: tuple[CanonicalActionResource, ...],
) -> bool:
    """判断Route冻结的执行事实是否仍是本Profile当前证明的那一组；纯比较，没有副作用。

    比较五项：资源声明（进程资源属性含Profile、镜像证明与Owner能力摘要，凭据资源含版本）、
    能力证据（容器引擎）、沙箱绑定、按平台绑定后的命令环境、凭据版本绑定。升级改变Owner实现、
    容器引擎或镜像变化、凭据轮换时其中至少一项不同。执行器的`_validate_process_route`与Router
    执行前的`_verify_process_route_current`都用它，两处判断不会分叉。

    Args:
        owner: 已验证的Process Profile，提供当前的能力、沙箱、环境与凭据绑定。
        route: 待核对的Action Route。
        expected: `_expected_process_resources`按当前证明重新推导的资源声明。

    Returns:
        五项全部相同时为True。
    """
    return (
        route.resources == expected
        and route.execution.capabilities == owner.capabilities
        and route.execution.sandbox == owner.sandbox
        and route.execution.environment
        == bind_environment(owner.environment, platform=route.execution.workspace.platform)
        and route.execution.secrets == owner.secret_bindings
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
    """重新解析公共参数并核对Action Route所有安全绑定；执行器的最后一道核对。

    流程：
    1. 还原依赖目录并按当前证明重新推导资源声明（`_expected_process_resources`）；
    2. 比对Route与重新推导的结果：工具名、执行器标识、调用参数与执行事实
       （`_process_route_matches_attestation`），任一项不同即抛错。
    本函数只核对，不运行命令。执行事实不再成立的计划正常情况下已被Router在Claim之前以
    `execution_plan_stale`结束（`_verify_process_route_current`）。

    Args:
        owner: 已验证的Process Profile。
        workspace_root: 把Route里的Workspace标识解析成工作区根。
        route: 待执行或待对账的已批准Action Route。
        arguments: 已按本Profile合同解码的参数。
        dependency_environments: 依赖目录登记处；`None`表示本次启动没有绑定登记处。
        allow_quarantined: 为真时接受已隔离的依赖目录（只有对账路径传真）。

    Returns:
        Profile开启持久依赖时返回依赖目录映射（位置名到宿主路径与权限），交给Process Owner
        挂载；未开启时返回`None`。

    Raises:
        KernelError: `task_dependencies_unavailable`，需要依赖目录却没有登记处；
            `process_profile_plan_mismatch`，Route与重新推导的结果不一致；以及
            `resolve_run_profile`与依赖目录还原抛出的错误。
    """

    expected, external_roots = _expected_process_resources(
        owner,
        workspace_root,
        route,
        arguments,
        dependency_environments,
        allow_quarantined=allow_quarantined,
    )
    descriptor = process_profile_descriptor(owner.profile)
    if (
        route.binding.tool != descriptor.name
        or route.binding.executor_id != process_executor_id(owner.profile)
        or route.invocation.arguments != arguments.model_dump(mode="json")
        or not _process_route_matches_attestation(owner, route, expected)
    ):
        raise KernelError("process_profile_plan_mismatch", "Process Profile与Action Route不匹配")
    return external_roots


def _verify_process_route_current(
    owner: VerifiedProductProcessProfile,
    workspace_root: WorkspaceRootResolver,
    route: ActionRoutePlan,
    arguments: BaseModel,
    dependency_environments: TaskDependencyEnvironments | None,
) -> None:
    """Router执行前（Claim之前）的复核：Route冻结的执行事实必须仍是本Profile当前证明的那一组。

    升级会改变Owner实现摘要；容器引擎、镜像与凭据版本也可能在两次启动之间变化。升级前规划、
    升级后才批准的计划在这里被发现时，Router以`ready→failed`（`execution_plan_stale`）结束它，
    执行器不被调用；留到执行器的`_validate_process_route`才发现，Route已被Claim，确定没有执行
    的命令会被记成未知效果。

    流程：
    1. 按本Profile的合同重新解码参数；
    2. 还原依赖目录（不接受已隔离的目录）并按当前证明重新推导资源声明；
    3. 用`_process_route_matches_attestation`比较执行事实，不同则抛出`execution_plan_stale`。
    工具名、执行器标识由Router的绑定复核保证；调用参数的一致性仍由`_validate_process_route`兜底。

    Args:
        owner: 已验证的Process Profile，即本次启动注册的那一份。
        workspace_root: 把Route里的Workspace标识解析成工作区根。
        route: Router待执行的Action Route。
        arguments: Router按注册解码器还原的参数。
        dependency_environments: 依赖目录登记处；`None`表示本次启动没有绑定登记处。

    Raises:
        KernelError: `execution_plan_stale`，执行事实已与当前证明不一致；第 1、2 步的错误原样
            传出（`process_profile_arguments_invalid`、`task_dependencies_unavailable`、
            依赖目录校验与`workspace_root`的错误）。
    """
    checked = _arguments(arguments, owner)
    expected, _ = _expected_process_resources(
        owner, workspace_root, route, checked, dependency_environments, allow_quarantined=False
    )
    if not _process_route_matches_attestation(owner, route, expected):
        raise KernelError(
            "execution_plan_stale",
            "容器命令计划绑定的Owner实现、容器引擎、镜像、沙箱、环境或凭据版本已与当前宿主证明不一致",
        )


async def _process_output_document(
    owner: VerifiedProductProcessProfile,
    plan_id: UUID,
) -> TrustedProcessOutputDocument:
    """从Owner Ledger及持久输出重建经过摘要校验的终态文档。

    流程：
    1. 读取计划对应的Lease，状态必须是`exited`、`failed`或`unknown`之一；
    2. 并发读取持久化的标准输出与标准错误；
    3. 由Lease与两份输出构建可信输出文档，摘要与Lease记录不一致时报输出损坏。

    Args:
        owner: 已验证的Process Profile，提供Process Owner运行时。
        plan_id: 运行的计划标识，也是Owner里的进程标识。

    Returns:
        经过摘要校验的终态输出文档。

    Raises:
        KernelError: `process_not_terminal`，进程尚未终结；`process_output_corrupt`，输出与
            Lease记录的摘要不一致；以及Owner读取Lease或输出时的错误（例如
            `process_lease_not_found`）。
    """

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
    """把Owner终态转换为Router可持久化的确定结果或诚实不确定态。

    判定规则（自上而下第一条成立的生效）：
    1. 无法重建输出文档：执行路径为`unknown`，对账路径为`manual_intervention`，错误码
       `process_output_unavailable`，不带输出；
    2. Lease状态`unknown`：同上两种结果，错误码`process_state_unknown`；
    3. Lease状态`failed`：`failed`，`process_launch_failed`；
    4. 正常退出且退出码为 0：`succeeded`，没有错误码；
    5. 正常退出但退出码非 0：`failed`，`process_nonzero_exit`；
    6. 其他停止原因：`failed`，错误码按停止原因查表，表中没有的是`process_failed`。
    第 2～6 条的结果都带公开输出（含诊断预览）与输出文档JSONL的SHA-256。

    Args:
        owner: 已验证的Process Profile，提供Process Owner运行时。
        lease: 运行结束后Owner返回的Lease。
        origin: `execution`表示刚执行完，`recovery`表示对账；只影响不确定时给`unknown`
            还是`manual_intervention`（对账仍查不清时需要人工处理）。

    Returns:
        交给Router持久化的执行结果。
    """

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
        output=trusted_process_public_output(document),
        artifact_sha256=hashlib.sha256(body).hexdigest(),
        error_code=error_code,
    )


async def _process_execution_failure(
    owner: VerifiedProductProcessProfile,
    plan_id: UUID,
    error: KernelError,
) -> ActionExecutionOutcome:
    """根据可证明的Lease存在性区分前置失败与副作用不确定。

    流程：
    1. 读取计划对应的Lease；读取失败且错误码不是`process_lease_not_found`时，进程状态无从
       得知，结果为`unknown`（`process_state_unavailable`）；
    2. Lease不存在说明进程没有启动：若运行时的错误码属于启动前就会确定失败的那一组（环境、
       进程规格、沙箱、能力、审批、计划过期、凭据、输出保护），结果为`failed`
       （`process_preflight_failed`），否则为`unknown`（`process_effect_unknown`）；
    3. Lease存在时按它的终态折算（见`_process_lease_outcome`，执行路径）。

    Args:
        owner: 已验证的Process Profile，提供Process Owner运行时。
        plan_id: 运行的计划标识。
        error: Process Owner运行时抛出的错误。

    Returns:
        交给Router持久化的执行结果。
    """

    try:
        lease = owner.runtime.status(plan_id)
    except KernelError as missing:
        if missing.code != "process_lease_not_found":
            return ActionExecutionOutcome(kind="unknown", error_code="process_state_unavailable")
        # 这些错误码只会在进程启动之前出现；Lease又不存在，因此可以确定命令没有产生效果。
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
    """从批准的公共参数确定性派生Container执行合同并只经Process Owner运行。

    每个已验证的容器Profile一个实例，由`build_product_process_definition`创建并注册进
    Trusted Action Router；Router在审批之后调用`execute`，恢复时调用`reconcile`。实例只保存
    构造时的引用，不保存每次调用的状态。

    Attributes:
        owner: 已验证的容器Profile，含Process Owner运行时；输出发布器经它重建输出。
    """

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
            dependency_environments: 持久依赖目录的登记处；`None`表示没有登记处，此时Profile
                不能开启持久依赖。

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
        """把这次调用用的持久依赖目录标记为隔离；Profile没有开启持久依赖时什么都不做。

        Args:
            route: 结果不确定的那次调用的Action Route。

        Raises:
            KernelError: `task_dependencies_invalid`，Route与依赖目录对不上或已有标记不合规
                （见`TaskDependencyEnvironments.quarantine`）。
        """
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

        Args:
            route: 这次调用的Action Route。
            outcome: 已折算好的执行结果。
            stop_reason: Lease的停止原因；`None`表示调用方没有Lease（前置失败路径）。

        Returns:
            原样返回`outcome`。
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

        流程：
        1. 重新解码参数，核对Route的全部安全绑定，派生Container执行合同；
        2. 取本计划的批准检查点（Router没有记录时为`None`，交给Owner核对），解析工作区根；
        3. 在凭据环境内经Process Owner运行一次，凭据只在运行期间存在；
        4. 按Lease终态折算结果；
        5. 结果不确定或停止原因说明依赖目录状态不明时隔离依赖目录。
        第 3～4 步出现`KernelError`时：错误码是`process_cleanup_failed`则先隔离依赖目录，再按
        Lease是否存在折算为`failed`或`unknown`并返回；出现取消或其他异常时隔离依赖目录后
        原样抛出。

        Args:
            route: Router已批准的Action Route。
            arguments: Router交来的参数模型，会按本Profile合同重新解码。

        Returns:
            交给Router持久化的执行结果（`succeeded`、`failed`或`unknown`）。

        Raises:
            KernelError: `process_profile_arguments_invalid`、`process_profile_context_mismatch`或
                `process_profile_plan_mismatch`，参数或Route与本Profile不匹配（此时尚未运行）；
                依赖目录还原的错误；`product_workspace_mismatch`，Route的Workspace不是本次启动的工作区。
            asyncio.CancelledError: 运行中被取消；抛出前已隔离依赖目录。
        """
        # 第 1 步：只读核对，失败时尚未运行，直接抛出。
        checked = _arguments(arguments, self.owner)
        external_roots = _validate_process_route(
            self.owner, self._workspace_root, route, checked, self._dependency_environments
        )
        execution = _process_execution(self.owner, route, checked)
        # 第 2 步：批准检查点交给Owner核对，证明这次运行经过了审批。
        checkpoint = self._router.approval(route.execution.plan_id)
        workspace = self._workspace_root(route.execution.workspace.workspace_id)
        # 第 3、4 步：运行与折算；异常按文档字符串所述去向处理。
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

        流程：
        1. 重新解码参数，核对Route的全部安全绑定（接受已隔离的依赖目录），派生执行合同；
        2. 向Process Owner对账这份执行合同，取得Lease并按终态折算（对账路径）；
        3. Owner报`process_lease_not_found`时返回`failed`（`process_not_started`）；其他
           `KernelError`时隔离依赖目录并返回`manual_intervention`
           （`process_reconciliation_failed`）；取消与其他异常隔离依赖目录后原样抛出；
        4. 正常取得结果时，结果不确定或停止原因说明依赖目录状态不明则隔离依赖目录。

        Args:
            route: 效果未知的那次运行的Action Route。
            arguments: Router交来的参数模型，会按本Profile合同重新解码。

        Returns:
            交给Router持久化的对账结果（`succeeded`、`failed`或`manual_intervention`）。

        Raises:
            KernelError: 第 1 步核对失败时抛出，错误码同`execute`。
            asyncio.CancelledError: 对账中被取消；抛出前已隔离依赖目录。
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

        Args:
            plan_id: 运行的计划标识。

        Returns:
            经过摘要校验的终态输出文档。

        Raises:
            KernelError: `process_not_terminal`，进程尚未终结；`process_output_corrupt`，
                输出与Lease记录的摘要不一致；以及Lease不存在等Owner错误。
        """
        return await _process_output_document(self.owner, plan_id)


class ProductProcessOutputProvider:
    """把Owner重建正文绑定到Router审计摘要并查询优先发布Artifact。

    实现`TrustedActionOutputProvider`：Router在一次容器命令有了终态之后调用`output`，把完整
    输出归档为Artifact，再把公开输出交给模型。每个容器Profile一个实例，与该Profile的执行器
    配对创建。
    """

    def __init__(
        self,
        executor: ProductProcessActionExecutor,
        artifacts: SQLiteArtifactStore,
        *,
        workspace_scope: str,
    ) -> None:
        """绑定输出的来源与去处：从`executor`重建正文，发布到`artifacts`的`workspace_scope`下。

        Args:
            executor: 同一Profile的执行器，用来从Process Owner重建输出文档。
            artifacts: 归档命令输出的Artifact存储。
            workspace_scope: 归档Artifact所属的工作区范围标识。
        """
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

        流程：
        1. 检查取消；
        2. 从Process Owner重建输出文档并序列化为JSONL；
        3. 重建公开输出（`trusted-process-output/v4`），核对它的规范摘要等于审计记录的公开输出
           摘要、JSONL的SHA-256等于审计记录的Artifact摘要，任一不符即抛错，不归档；
        4. 以计划标识派生的UUIDv5作为Artifact标识归档JSONL，同一计划重复归档得到同一Artifact。

        Args:
            route: Router记录的Action Route快照，提供计划标识。
            thread: 调用所在的Thread；归档时以它的序号做乐观并发检查。
            turn: 调用所在的Turn。
            call: 模型发出的工具调用内容。
            expected_output_sha256: Router审计记录里公开输出的摘要。
            expected_artifact_sha256: Router审计记录里完整输出JSONL的SHA-256。
            cancel: 取消令牌；只在开始时检查一次。

        Returns:
            给模型的公开输出，并入归档Artifact的引用信息。

        Raises:
            KernelError: `trusted_action_output_mismatch`，重建的输出与Router审计记录的两个摘要
                对不上；以及重建输出与归档Artifact的错误。
        """
        cancel.checkpoint()
        document = await self._executor.output_document(route.plan.execution.plan_id)
        body = document.to_jsonl()
        # 重建结果必须与审计记录逐一相同；不同时不发布、不重放Process。0.10.0b1之前审计的v1～v3
        # 公开输出不再重建（ADR 0200），同样在这里以输出与审计不一致拒绝。
        public = trusted_process_public_output(document)
        if (
            canonical_digest(public) != expected_output_sha256
            or hashlib.sha256(body).hexdigest() != expected_artifact_sha256
        ):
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

    Args:
        owner: 已验证的容器Profile。
        router: Trusted Action Router，执行器从它取批准检查点。
        workspace_root: 把计划里的Workspace标识解析成工作区根。
        secrets: 执行时解析凭据的Secret Provider。
        dependency_environments: 持久依赖目录的登记处；Profile开启持久依赖时必须提供。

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
        """为Router还原已批准Route绑定的依赖目录（只在Profile开启持久依赖时注册）。

        Args:
            route: 已批准的Action Route。

        Returns:
            位置名到（依赖目录路径，读写执行权限）的单项映射。

        Raises:
            KernelError: `task_dependencies_unavailable`，没有依赖目录登记处；以及
                `TaskDependencyEnvironments.for_route`的错误。
        """
        if dependency_environments is None:
            raise KernelError("task_dependencies_unavailable", "任务依赖目录尚未绑定宿主Registry")
        return dependency_environments.for_route(route, owner.profile)

    def decode(arguments: dict[str, JsonValue]) -> BaseModel:
        """供Router按本Profile的选择器策略解码模型参数。

        Args:
            arguments: 模型给出的JSON参数。

        Returns:
            `RunCommandInput`或`RunProfileInput`。

        Raises:
            pydantic.ValidationError: 通用命令参数不符合合同。
            ValueError: 其他解码失败（见`_decode_arguments`）。
        """
        return _decode_arguments(owner.profile, arguments)

    def resolve(arguments: BaseModel, context: ActionPlanningContext) -> ResolvedAction:
        """供Router在规划时推导这次调用声明的资源（见`resolve_run_profile`）。

        Args:
            arguments: Router解码得到的参数模型。
            context: 本次调用的规划Context。

        Returns:
            这次调用声明使用的资源。

        Raises:
            KernelError: 参数、Context或依赖目录不符（见`resolve_run_profile`）。
        """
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
        verify_plan_current=lambda route, arguments: _verify_process_route_current(
            owner, workspace_root, route, arguments, dependency_environments
        ),
    )
    return definition, executor, descriptor
