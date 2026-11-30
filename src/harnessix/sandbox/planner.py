"""Sandbox与网络隔离：构造容器命令、执行身份与Sandbox Profile三种合同，并算出各自的摘要。

调用方只给出内容，摘要在这里计算；任何不符合合同的输入统一转成`KernelError`。
"""

from __future__ import annotations

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.processes.supervision_contracts import ProcessSpec
from harnessix.sandbox.contracts import (
    DEFAULT_CONTAINER_WORKSPACE,
    ContainerCommandSpec,
    ContainerExecutionSpec,
    ContainerSandboxProfile,
    NetworkPolicySnapshot,
    SandboxResourceLimits,
    WorkspaceMountMode,
)


def build_container_command(argv: tuple[str, ...], *, profile_digest: str) -> ContainerCommandSpec:
    """构造容器命令合同并算出摘要。

    Args:
        argv: 容器内要执行的命令行；第一项成为容器的entrypoint。
        profile_digest: 命令所绑定的Sandbox Profile摘要。

    Returns:
        通过合同校验的容器命令。

    Raises:
        KernelError: `sandbox_command_invalid`，argv或摘要不符合合同。
    """
    payload = {
        "spec_version": "harnessix.container-command/v1",
        "argv": list(argv),
        "profile_digest": profile_digest,
    }
    try:
        return ContainerCommandSpec(
            argv=argv,
            profile_digest=profile_digest,
            digest=canonical_digest(payload),
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("sandbox_command_invalid", "容器命令无效") from None


def build_container_execution(
    command: ContainerCommandSpec,
    process: ProcessSpec,
    *,
    owner_capability_digest: str,
) -> ContainerExecutionSpec:
    """把容器命令、进程规格与Owner能力摘要绑成一次执行的合同，并算出摘要。

    Args:
        command: 容器命令。
        process: 进程规格；必须是与`command`同一条argv的非终端调用，它的process_id
            就是这次执行的身份。
        owner_capability_digest: 将要拉起引擎CLI的Process Owner的能力摘要。

    Returns:
        通过合同校验的执行合同。

    Raises:
        KernelError: `sandbox_execution_invalid`，各部分互不一致或不符合合同。
    """
    payload = {
        "spec_version": "harnessix.container-execution/v1",
        "command": command.model_dump(mode="json", warnings="error"),
        "process": process.model_dump(mode="json", warnings="error"),
        "owner_capability_digest": owner_capability_digest,
    }
    try:
        return ContainerExecutionSpec(
            command=command,
            process=process,
            owner_capability_digest=owner_capability_digest,
            digest=canonical_digest(payload),
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("sandbox_execution_invalid", "容器执行合同无效") from None


def build_container_sandbox_profile(
    *,
    image: str,
    workspace_mode: WorkspaceMountMode,
    network: NetworkPolicySnapshot,
    limits: SandboxResourceLimits | None = None,
    run_as: str = "65532:65532",
    egress_gateway_digest: str | None = None,
    task_dependencies: bool = False,
    workspace_path: str = DEFAULT_CONTAINER_WORKSPACE,
    environment: tuple[tuple[str, str], ...] = (),
) -> ContainerSandboxProfile:
    """构造容器Sandbox Profile并算出摘要。

    `task_dependencies`、`workspace_path`与`environment`取默认值时不进入摘要，与Profile
    合同序列化时省略它们的规则一致。

    Args:
        image: 以`@sha256:`摘要固定的镜像引用。
        workspace_mode: 工作区的挂载方式。
        network: 网络策略快照。
        limits: 资源上限；为None时用`SandboxResourceLimits`的默认值。
        run_as: 容器内进程的`uid:gid`，两者都不能是 0；缺省`65532:65532`。
        egress_gateway_digest: 出口网关摘要；选择性网络必须提供，其余模式必须为None。
        task_dependencies: 是否挂载任务依赖目录。
        workspace_path: 工作区在容器内的挂载点。
        environment: 固定的非Secret环境预设，须按名称排序。

    Returns:
        通过合同校验的Profile。

    Raises:
        KernelError: `sandbox_profile_invalid`，任一项不符合Profile合同。
    """
    selected_limits = limits or SandboxResourceLimits()
    # 摘要载荷；下面三个字段取默认值时不放进载荷，与合同序列化省略它们的规则一致。
    payload: dict[str, object] = {
        "spec_version": "harnessix.container-sandbox-profile/v1",
        "image": image,
        "workspace_mode": workspace_mode,
        "run_as": run_as,
        "limits": selected_limits.model_dump(mode="json", warnings="error"),
        "network": network.model_dump(mode="json", warnings="error"),
        "egress_gateway_digest": egress_gateway_digest,
    }
    if task_dependencies:
        payload["task_dependencies"] = task_dependencies
    if workspace_path != DEFAULT_CONTAINER_WORKSPACE:
        payload["workspace_path"] = workspace_path
    if environment:
        payload["environment"] = [list(item) for item in environment]
    try:
        return ContainerSandboxProfile(
            image=image,
            workspace_mode=workspace_mode,
            run_as=run_as,
            limits=selected_limits,
            network=network,
            egress_gateway_digest=egress_gateway_digest,
            task_dependencies=task_dependencies,
            workspace_path=workspace_path,
            environment=environment,
            digest=canonical_digest(payload),
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("sandbox_profile_invalid", "容器Sandbox Profile无效") from None
