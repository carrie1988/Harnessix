"""Sandbox与网络隔离：容器启动前对照Execution Plan的逐项核对。

`ContainerCommandBuilder.prepare`（见`container.py`）在生成引擎argv之前依次调用本模块的步骤，确认
意图参数、非Secret环境、Secret注入目标、Workspace与任务依赖根都与已批准的Execution Plan一致，
并把受管代理变量并入环境。任何一项不一致时，对应步骤抛出`KernelError`，`prepare`不生成argv，
容器也不会启动：核对失败的执行不会“按现场状态”继续。

本模块只做核对与纯计算，不运行引擎CLI，也不格式化argv。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from pydantic import JsonValue

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import ExecutionPlanV2, normalize_variable_name
from harnessix.execution.planner import bind_environment
from harnessix.sandbox.contracts import (
    ContainerCommandSpec,
    ContainerExecutionSpec,
    ContainerSandboxProfile,
)
from harnessix.secrets.provider import ResolvedSecretEnvironment
from harnessix.workspace.contracts import ExternalRoot, ResourceAccess
from harnessix.workspace.snapshot import verify_workspace_snapshot

# 调用方给出的Workspace之外的宿主目录：location → (宿主路径, 授予的访问)。
ExternalRoots = Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]]
# 任务依赖根在Workspace Snapshot里的location写法：`deps_`加 32 位小写十六进制。
_TASK_DEPENDENCY_LOCATION = re.compile(r"deps_[0-9a-f]{32}")
# 任务依赖根必须同时获得的三种访问，计划声明与调用方授权都必须恰好是这个元组。
_TASK_DEPENDENCY_ACCESS: tuple[ResourceAccess, ...] = ("read", "write", "execute")
# 传给容器的非Secret环境最多 128 个变量。
_MAX_ENVIRONMENT_VARIABLES_COUNT = 128
# 非Secret环境的总大小上限：每个变量按`NAME=value`加结尾的NUL计，即名字与值的UTF-8字节数之和再加 2。
_MAX_ENVIRONMENT_BYTES = 65536


def select_approved_arguments(
    command: ContainerCommandSpec | ContainerExecutionSpec,
    intent_arguments: Mapping[str, JsonValue] | None,
) -> dict[str, JsonValue]:
    """返回要与计划意图比对的参数，不把派生的执行合同误当作用户意图。

    若调用方给出了审批时冻结的公开调用参数`intent_arguments`，则返回它的副本；否则返回`command`
    的JSON形式。

    Args:
        command: 容器命令或执行合同。
        intent_arguments: 审批时冻结的公开调用参数；`None`表示没有冻结的参数。

    Returns:
        新字典，可被调用方修改而不影响输入。
    """

    if intent_arguments is not None:
        return dict(intent_arguments)
    return command.model_dump(mode="json", warnings="error")


def verify_plan_environment(
    plan: ExecutionPlanV2, environment: Mapping[str, str]
) -> dict[str, str]:
    """校验非Secret环境，并确认按计划平台绑定后与计划记录的环境绑定相同。

    Args:
        plan: 已批准的计划。
        environment: 调用方给出的非Secret环境。

    Returns:
        校验后的环境副本（新字典），调用方可以修改它而不影响`environment`。

    Raises:
        KernelError: `sandbox_environment_invalid`（环境不符合`_validate_environment`
            的契约）；`execution_plan_stale`（环境与计划不一致，说明计划批准后环境已经变化）。
    """
    checked = _validate_environment(environment)
    if bind_environment(checked, platform=plan.workspace.platform) != plan.environment:
        raise KernelError("execution_plan_stale", "容器环境与Execution Plan不一致")
    return checked


def _validate_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """复制并校验传给容器的非Secret环境。

    契约：变量数不超过`_MAX_ENVIRONMENT_VARIABLES_COUNT`；名字与值都是`str`；名字非空，且不含`=`
    与NUL；值不含NUL；总大小不超过`_MAX_ENVIRONMENT_BYTES`。`environment`无法复制成字典、
    含有无法编码为UTF-8的字符，或违反任一条契约时，都抛出同一个错误。

    Args:
        environment: 调用方给出的非Secret环境。

    Returns:
        环境的副本（新字典）。

    Raises:
        KernelError: `sandbox_environment_invalid`。
    """

    try:
        checked = dict(environment)
        if (
            len(checked) > _MAX_ENVIRONMENT_VARIABLES_COUNT
            or any(
                type(name) is not str
                or type(value) is not str
                or not name
                or "=" in name
                or "\0" in name
                or "\0" in value
                for name, value in checked.items()
            )
            or sum(len(name.encode()) + len(value.encode()) + 2 for name, value in checked.items())
            > _MAX_ENVIRONMENT_BYTES
        ):
            raise ValueError
    except (UnicodeError, ValueError, TypeError):
        raise KernelError("sandbox_environment_invalid", "容器环境不符合契约") from None
    return checked


def verify_secret_bindings(
    plan: ExecutionPlanV2, secrets: ResolvedSecretEnvironment | None
) -> None:
    """确认已解析的Secret与计划里的Secret绑定是同一组`(注入目标, 名称, 版本)`。

    两边都按集合比较，顺序不影响结果；`secrets`为None时视为没有Secret，计划里也必须没有Secret
    绑定。注入目标按`normalize_variable_name`的平台规则比较：Windows上不区分大小写。

    Args:
        plan: 已批准的计划。
        secrets: 已解析的Secret；`None`表示没有Secret。

    Raises:
        KernelError: `secret_binding_mismatch`（两组绑定不同）；`secret_scope_closed`（`secrets`
            已被关闭，无法读取绑定）。
    """
    platform = plan.workspace.platform
    actual_bindings = () if secrets is None else secrets.bindings()
    normalized_actual = {
        (normalize_variable_name(target, platform), name, version)
        for target, name, version in actual_bindings
    }
    normalized_expected = {
        (normalize_variable_name(binding.target, platform), binding.name, binding.version)
        for binding in plan.secrets
    }
    if normalized_actual != normalized_expected:
        raise KernelError("secret_binding_mismatch", "Secret注入目标与Execution Plan不一致")


def verify_workspace(
    plan: ExecutionPlanV2,
    profile: ContainerSandboxProfile,
    workspace: str | Path,
    external_roots: ExternalRoots | None,
) -> tuple[Path, Path | None]:
    """核对Workspace与任务依赖根同计划一致。

    按顺序确认：
    1. `workspace`是绝对路径，否则抛出`sandbox_workspace_invalid`；
    2. 任务依赖根符合Profile的声明（见`resolve_task_dependency_root`）；
    3. Workspace当前内容与计划里的Workspace Snapshot一致（`verify_workspace_snapshot`），
       否则抛出`execution_plan_stale`或`workspace_*`错误；
    4. 计划持有Workspace根目录的相应权限（见`_verify_workspace_permission`）。
    任一步失败都不再执行后面的步骤。

    Args:
        plan: 已批准的计划，持有Workspace Snapshot与资源权限。
        profile: 计划所绑定的Sandbox Profile。
        workspace: 宿主上的工作区路径，必须是绝对路径。
        external_roots: 调用方授权的外部根；`None`表示没有。

    Returns:
        `(Workspace根路径, 任务依赖根的宿主目录)`；Profile不挂载任务依赖时第二项为None。

    Raises:
        KernelError: `sandbox_workspace_invalid`、`sandbox_capability_mismatch`、
            `execution_plan_stale`；重新观察Workspace时出现的`workspace_*`错误原样传出。
    """
    root = Path(workspace)
    if not root.is_absolute():
        raise KernelError("sandbox_workspace_invalid", "容器Workspace必须是绝对路径")
    dependency_root = resolve_task_dependency_root(plan, profile, root, external_roots)
    verify_workspace_snapshot(plan.workspace, root, external_roots=external_roots)
    _verify_workspace_permission(plan, profile)
    return root, dependency_root


def resolve_task_dependency_root(
    plan: ExecutionPlanV2,
    profile: ContainerSandboxProfile,
    workspace: Path,
    external_roots: ExternalRoots | None,
) -> Path | None:
    """确认任务依赖根只来自宿主绑定的单一目录，并返回该目录；容器内的挂载点不取自执行意图。

    安全边界：任务依赖根是Workspace之外唯一允许挂进容器的宿主目录，而且容器对它可写可执行。
    下面的每条要求都用来防止执行意图把任意宿主目录挂进容器，或借符号链接、
    目录嵌套绕过只读的Workspace挂载。

    若Profile没有声明任务依赖，则计划与调用方都不能带外部根。若声明了，则要求：
    1. Workspace以只读模式挂载，计划与调用方各自恰有一个外部根；
    2. 两边是同一个`deps_<32 位十六进制>`位置，且都授予读、写、执行（`_verify_dependency_grant`）；
    3. 计划里Workspace之外的资源恰好是该根目录的这三条权限（`_verify_dependency_permissions`）；
    4. 宿主目录是绝对路径、不是符号链接、是真实目录，并且与Workspace互不包含
       （`_resolve_dependency_directory`）。

    Args:
        plan: 已批准的计划。
        profile: 计划所绑定的Sandbox Profile，`task_dependencies`决定是否挂载。
        workspace: 宿主上的工作区绝对路径。
        external_roots: 调用方授权的外部根；`None`表示没有。

    Returns:
        要挂到容器内固定位置`/harnessix/deps`的宿主目录（已解析为真实路径）；不挂载时为None。

    Raises:
        KernelError: `sandbox_capability_mismatch`（第1到3条的声明、授权或权限不相符）；
            `sandbox_workspace_invalid`（第4条，宿主目录不符合要求或无法访问）。
    """

    declared = plan.workspace.external_roots
    actual = external_roots or {}
    if not profile.task_dependencies:
        if declared or actual:
            raise KernelError("sandbox_capability_mismatch", "容器Profile未声明任务依赖挂载")
        return None
    if profile.workspace_mode != "read_only" or len(declared) != 1 or len(actual) != 1:
        raise KernelError("sandbox_capability_mismatch", "任务依赖必须绑定单一根和只读Workspace")
    dependency = declared[0]
    _verify_dependency_grant(dependency, actual)
    _verify_dependency_permissions(plan, dependency.location)
    return _resolve_dependency_directory(Path(actual[dependency.location][0]), workspace)


def _verify_dependency_grant(dependency: ExternalRoot, actual: ExternalRoots) -> None:
    """确认计划声明的根与调用方授权的根是同一个位置，且双方都授予读、写、执行。

    计划声明的位置必须符合`_TASK_DEPENDENCY_LOCATION`；调用方授权的位置集合必须只含这一个位置。
    先比较位置集合，再读取该位置的授权，所以调用方缺少该位置时不会出现`KeyError`。

    Args:
        dependency: 计划快照里声明的唯一外部根。
        actual: 调用方授权的外部根。

    Raises:
        KernelError: `sandbox_capability_mismatch`，位置写法、声明的访问或调用方的授权不符。
    """
    if (
        _TASK_DEPENDENCY_LOCATION.fullmatch(dependency.location) is None
        or dependency.access != _TASK_DEPENDENCY_ACCESS
        or set(actual) != {dependency.location}
        or actual[dependency.location][1] != _TASK_DEPENDENCY_ACCESS
    ):
        raise KernelError("sandbox_capability_mismatch", "任务依赖根或访问授权不匹配")


def _verify_dependency_permissions(plan: ExecutionPlanV2, location: str) -> None:
    """确认计划里Workspace之外的资源恰好是依赖根目录（路径`.`）的读、写、执行三条目录权限。

    Args:
        plan: 已批准的计划。
        location: 依赖根的位置名。

    Raises:
        KernelError: `sandbox_capability_mismatch`，权限多于或少于三条，
            或其中有不是针对依赖根目录本身的权限。
    """
    resources = tuple(item for item in plan.workspace.resources if item.location != "workspace")
    granted = {(item.location, item.path, item.access, item.kind) for item in resources}
    expected = {(location, ".", access, "directory") for access in _TASK_DEPENDENCY_ACCESS}
    if len(resources) != 3 or granted != expected:
        raise KernelError("sandbox_capability_mismatch", "任务依赖根缺少完整目录Permission")


def _resolve_dependency_directory(source: Path, workspace: Path) -> Path:
    """把依赖根的宿主路径解析为真实目录，并确认它独立于Workspace。

    要求：`source`是绝对路径；`source`本身不是符号链接（先检查再解析，所以符号链接不会被跟随）；
    解析后是真实存在的目录；解析后的目录与解析后的Workspace互不包含。依赖根在容器内可写，
    若两者有包含关系，容器经依赖根的写入就会改动以只读方式挂载的Workspace。

    Args:
        source: 调用方授权的依赖根宿主路径。
        workspace: 宿主上的工作区路径。

    Returns:
        解析后的依赖根绝对路径。

    Raises:
        KernelError: `sandbox_workspace_invalid`，不满足上述任一要求，或路径不存在、无法访问。
    """
    try:
        if not source.is_absolute() or source.is_symlink():
            raise ValueError
        source = source.resolve(strict=True)
        root = workspace.resolve(strict=True)
        if not source.is_dir() or source.is_relative_to(root) or root.is_relative_to(source):
            raise ValueError
    except (OSError, ValueError):
        raise KernelError(
            "sandbox_workspace_invalid", "任务依赖根必须独立于源码且不能是符号链接"
        ) from None
    return source


def _verify_workspace_permission(plan: ExecutionPlanV2, profile: ContainerSandboxProfile) -> None:
    """确认计划持有Workspace根目录（路径`.`）的相应目录权限。

    `read_write`模式要求写权限；`read_only`与`snapshot`模式要求读权限。

    Args:
        plan: 已批准的计划。
        profile: 决定挂载方式的Sandbox Profile。

    Raises:
        KernelError: `sandbox_capability_mismatch`，计划里没有这条目录权限。
    """
    # 快照模式只读取真实Workspace；容器的写入落在一次性副本上，所以只需要读权限。
    required_access = "write" if profile.workspace_mode == "read_write" else "read"
    if not any(
        item.location == "workspace"
        and item.path == "."
        and item.access == required_access
        and item.kind == "directory"
        for item in plan.workspace.resources
    ):
        raise KernelError("sandbox_capability_mismatch", "容器根挂载缺少对应Permission")


def build_launch_environment(
    environment: dict[str, str],
    secret_environment: Mapping[str, str],
    proxy_environment: Mapping[str, str],
    presets: tuple[tuple[str, str], ...],
) -> tuple[dict[str, str], set[str]]:
    """把受管代理变量并入非Secret环境，并确认三方变量互不覆盖。

    受管变量指由Harnessix给值的变量：调用方的非Secret环境、Secret与受管代理变量。规则有两条：
    调用方环境与Secret都不能使用代理变量名，否则容器内的代理设置会被调用方改写；Profile
    的环境预设不能与任何受管变量重名，否则预设会在argv里覆盖受管的值。

    Args:
        environment: 已校验的非Secret环境。
        secret_environment: Secret注入目标到明文的映射；只取变量名，不读值以外的信息。
        proxy_environment: 受管代理变量；非选择性网络时为空。
        presets: Profile的环境预设。

    Returns:
        `(引擎CLI进程的非Secret环境（新字典，调用方变量在前、代理变量在后）, 全部受管变量名)`。

    Raises:
        KernelError: `sandbox_environment_invalid`，违反上述任一条规则。
    """
    caller_names = set(environment) | set(secret_environment)
    if caller_names & set(proxy_environment):
        raise KernelError("sandbox_environment_invalid", "容器环境覆盖了受管网络配置")
    base_environment = {**environment, **proxy_environment}
    managed_names = set(base_environment) | set(secret_environment)
    if any(name in managed_names for name, _ in presets):
        raise KernelError("sandbox_environment_invalid", "容器环境预设覆盖了受管变量")
    return base_environment, managed_names
