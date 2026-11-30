"""Sandbox与网络隔离：容器启动前对照Execution Plan的逐项核对。

`ContainerCommandBuilder.prepare`（见`container.py`）在生成引擎argv之前调用这里的步骤：确认意图参数、
非Secret环境、Secret注入目标、工作区与任务依赖根都与已批准的计划一致，并把受管代理变量并入环境。
任何一项不符都抛`KernelError`，不按现状执行。

本模块只做核对与纯计算，不运行引擎CLI，也不格式化argv。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from pydantic import JsonValue

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import ExecutionPlanV2
from harnessix.execution.planner import bind_environment
from harnessix.sandbox.contracts import (
    ContainerCommandSpec,
    ContainerExecutionSpec,
    ContainerSandboxProfile,
)
from harnessix.secrets.provider import ResolvedSecretEnvironment
from harnessix.workspace.contracts import ExternalRoot, PlatformKind, ResourceAccess
from harnessix.workspace.snapshot import verify_workspace_snapshot

# 调用方给出的工作区之外的宿主目录：location → (宿主路径, 授予的访问)。
ExternalRoots = Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]]
# 任务依赖根在Workspace Snapshot里的location写法，以及它必须同时获得的三种访问。
_TASK_DEPENDENCY_LOCATION = re.compile(r"deps_[0-9a-f]{32}")
_TASK_DEPENDENCY_ACCESS: tuple[ResourceAccess, ...] = ("read", "write", "execute")


def approved_arguments(
    command: ContainerCommandSpec | ContainerExecutionSpec,
    intent_arguments: Mapping[str, JsonValue] | None,
) -> dict[str, JsonValue]:
    """选择审批时冻结的公共参数，不把派生执行合同误作用户意图。"""

    if intent_arguments is not None:
        return dict(intent_arguments)
    return command.model_dump(mode="json", warnings="error")


def plan_environment(plan: ExecutionPlanV2, environment: Mapping[str, str]) -> dict[str, str]:
    """校验非Secret环境，并确认它与计划绑定的环境相同；返回校验后的副本。

    Raises:
        KernelError: `sandbox_environment_invalid`（环境不符合契约）；
            `execution_plan_stale`（环境与计划不一致）。
    """
    checked = _validated_environment(environment)
    if bind_environment(checked, platform=plan.workspace.platform) != plan.environment:
        raise KernelError("execution_plan_stale", "容器环境与Execution Plan不一致")
    return checked


def _validated_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """复制并校验传给容器的非Secret环境。"""

    try:
        checked = dict(environment)
        if (
            len(checked) > 128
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
            > 65536
        ):
            raise ValueError
    except (UnicodeError, ValueError, TypeError):
        raise KernelError("sandbox_environment_invalid", "容器环境不符合契约") from None
    return checked


def verify_secret_bindings(
    plan: ExecutionPlanV2, secrets: ResolvedSecretEnvironment | None
) -> None:
    """确认已解析的Secret与计划里的Secret绑定是同一组`(注入目标, 名称, 版本)`。

    Raises:
        KernelError: `secret_binding_mismatch`（两组绑定不同）；`secret_scope_closed`。
    """
    platform = plan.workspace.platform
    actual_bindings = () if secrets is None else secrets.bindings()
    normalized_actual = {
        (_comparable_target(target, platform), name, version)
        for target, name, version in actual_bindings
    }
    normalized_expected = {
        (_comparable_target(binding.target, platform), binding.name, binding.version)
        for binding in plan.secrets
    }
    if normalized_actual != normalized_expected:
        raise KernelError("secret_binding_mismatch", "Secret注入目标与Execution Plan不一致")


def _comparable_target(target: str, platform: PlatformKind) -> str:
    """Secret注入目标的比较形式：Windows的环境变量名不区分大小写，按casefold比较。"""
    return target.casefold() if platform == "windows" else target


def checked_workspace(
    plan: ExecutionPlanV2,
    profile: ContainerSandboxProfile,
    workspace: str | Path,
    external_roots: ExternalRoots | None,
) -> tuple[Path, Path | None]:
    """核对工作区与任务依赖根同计划一致。

    依次确认：工作区是绝对路径；任务依赖根符合Profile声明（见`task_dependency_source`）；
    工作区内容同计划里的Workspace Snapshot一致；计划持有工作区根目录的相应权限。

    Returns:
        `(工作区根路径, 任务依赖根的宿主目录)`；不挂载任务依赖时第二项为None。

    Raises:
        KernelError: `sandbox_workspace_invalid`、`sandbox_capability_mismatch`、
            `execution_plan_stale`；重新观察工作区时出现的`workspace_*`错误原样传出。
    """
    root = Path(workspace)
    if not root.is_absolute():
        raise KernelError("sandbox_workspace_invalid", "容器Workspace必须是绝对路径")
    dependency_source = task_dependency_source(plan, profile, root, external_roots)
    verify_workspace_snapshot(plan.workspace, root, external_roots=external_roots)
    _verify_workspace_permission(plan, profile)
    return root, dependency_source


def task_dependency_source(
    plan: ExecutionPlanV2,
    profile: ContainerSandboxProfile,
    workspace: Path,
    external_roots: ExternalRoots | None,
) -> Path | None:
    """只允许宿主绑定的单一任务依赖根，容器目标不能来自执行意图。

    Profile没有声明任务依赖时，计划与调用方都不能带外部根。声明了则要求：工作区以只读方式挂载；
    计划与调用方各自恰有同一个`deps_<32位十六进制>`根，并授予读、写、执行；计划里工作区之外的资源
    恰好是该根目录的这三条权限；宿主目录是真实目录、不是符号链接，并且与工作区互不包含。

    Returns:
        要挂到容器内固定位置`/harnessix/deps`的宿主目录（已解析）；不挂载时为None。

    Raises:
        KernelError: `sandbox_capability_mismatch`（声明、授权或权限不相符）；
            `sandbox_workspace_invalid`（宿主目录不符合要求）。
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
    return _dependency_source(Path(actual[dependency.location][0]), workspace)


def _verify_dependency_grant(dependency: ExternalRoot, actual: ExternalRoots) -> None:
    """确认计划声明的根与调用方授权的根是同一个`deps_<32位十六进制>`位置，且双方都授予读、写、执行。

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
    """确认计划里工作区之外的资源恰好是依赖根目录的读、写、执行三条权限。

    Raises:
        KernelError: `sandbox_capability_mismatch`，多了、少了或不是对根目录的权限。
    """
    resources = tuple(item for item in plan.workspace.resources if item.location != "workspace")
    granted = {(item.location, item.path, item.access, item.kind) for item in resources}
    expected = {(location, ".", access, "directory") for access in _TASK_DEPENDENCY_ACCESS}
    if len(resources) != 3 or granted != expected:
        raise KernelError("sandbox_capability_mismatch", "任务依赖根缺少完整目录Permission")


def _dependency_source(source: Path, workspace: Path) -> Path:
    """解析依赖根的宿主目录：必须是绝对路径、不是符号链接、是真实目录，且与工作区互不包含。

    Returns:
        解析后的依赖根绝对路径。

    Raises:
        KernelError: `sandbox_workspace_invalid`，宿主目录不符合上述任一要求或无法访问。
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
    """确认计划持有工作区根目录的相应权限：读写模式要写权限，只读与快照模式要读权限。

    Raises:
        KernelError: `sandbox_capability_mismatch`，计划里没有这条目录权限。
    """
    # 快照模式只读取真实工作区；写入落在一次性副本上。
    required_access = "write" if profile.workspace_mode == "read_write" else "read"
    if not any(
        item.location == "workspace"
        and item.path == "."
        and item.access == required_access
        and item.kind == "directory"
        for item in plan.workspace.resources
    ):
        raise KernelError("sandbox_capability_mismatch", "容器根挂载缺少对应Permission")


def launch_environment(
    environment: dict[str, str],
    secret_environment: Mapping[str, str],
    proxy_environment: Mapping[str, str],
    presets: tuple[tuple[str, str], ...],
) -> tuple[dict[str, str], set[str]]:
    """把受管代理变量并入非Secret环境，并确认没有任何一方覆盖别人的变量。

    调用方环境与Secret不能占用代理变量名；Profile的环境预设不能覆盖“由我们给值”的任何变量
    （调用方环境、Secret与受管代理）。

    Returns:
        `(引擎CLI进程的非Secret环境（新字典）, 由我们给值的全部变量名)`。

    Raises:
        KernelError: `sandbox_environment_invalid`，出现上述任一种重名。
    """
    caller_names = set(environment) | set(secret_environment)
    if caller_names & set(proxy_environment):
        raise KernelError("sandbox_environment_invalid", "容器环境覆盖了受管网络配置")
    base_environment = {**environment, **proxy_environment}
    managed_names = set(base_environment) | set(secret_environment)
    if any(name in managed_names for name, _ in presets):
        raise KernelError("sandbox_environment_invalid", "容器环境预设覆盖了受管变量")
    return base_environment, managed_names
