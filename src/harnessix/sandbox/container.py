"""Sandbox与网络隔离：准备固定镜像、资源和网络约束的Container进程。

`ContainerCommandBuilder`把已批准的Execution Plan、Sandbox Profile与容器命令同现场逐项核对，
再翻译成一条固定形状的`docker run`兼容argv（只读根文件系统、去除全部capability、资源上限、
指定网络）。它还负责按执行身份查询与删除容器，以及创建与删除快照模式的工作区副本。
Secret的值只经环境传递，不进入argv。

本模块不启动容器进程，也不读取容器输出：argv交给Process Supervisor（见`process_runtime.py`）或
MCP的stdio客户端去运行。引擎CLI在这里只用于只读查询与`container rm`。
"""

from __future__ import annotations

import csv
import io
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from pydantic import JsonValue

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import (
    ExecutionApprovalCheckpoint,
    ExecutionPlanV2,
    execution_is_approved,
)
from harnessix.sandbox import container_plan_checks as plan_checks
from harnessix.sandbox.capabilities import (
    ContainerEngineProbe,
    container_resource_probe_command,
    executable_identity_digest,
    verify_container_resource_support,
)
from harnessix.sandbox.contracts import (
    ContainerCommandSpec,
    ContainerExecutionSpec,
    ContainerSandboxProfile,
    ManagedEgressBinding,
    NetworkPolicySnapshot,
)
from harnessix.sandbox.network_isolation import attest_internal_network
from harnessix.sandbox.workspace_snapshot import copy_tree, grant_sandbox_write
from harnessix.secrets.provider import ResolvedSecretEnvironment
from harnessix.tools.contracts import Revision
from harnessix.workspace.contracts import ResourceAccess

# 执行一条引擎查询或控制命令的函数：参数是(argv, 超时秒数)，返回字节输出；测试用它替换真实引擎。
InspectRunner = Callable[[Sequence[str], float], subprocess.CompletedProcess[bytes]]
# `container ls`按固定模板输出的一行：容器ID|容器名|process-id标签|execution-spec标签。
_CONTAINER_ROW = re.compile(
    rb"^(?P<id>[0-9a-f]{12,64})\|(?P<name>harnessix-process-[0-9a-f]{32})"
    rb"\|(?P<process>[0-9a-f-]{36})\|(?P<execution>[0-9a-f]{64})$"
)
# 每个容器固定的进程级限制：容器内进程最多打开 1024 个文件描述符（软、硬上限相同）；
# 引擎停止容器时先发停止信号，等待 5 秒后仍未退出才强制结束。
_PROCESS_LIMIT_ARGUMENTS = ("--ulimit", "nofile=1024:1024", "--stop-timeout", "5")


def _run_inspect(argv: Sequence[str], timeout_seconds: float) -> subprocess.CompletedProcess[bytes]:
    """默认的引擎命令执行器：环境里只有系统默认PATH，输出按字节返回。

    Args:
        argv: 引擎命令，`argv[0]`是引擎CLI的绝对路径；不经shell解释。
        timeout_seconds: 超时，单位秒；超时后子进程被终止。

    Returns:
        执行结果，stdout与stderr按字节捕获；非零退出码不抛错，由调用方判断。

    Raises:
        subprocess.TimeoutExpired: 超时。
        OSError: 引擎CLI无法运行。
    """
    return subprocess.run(
        argv,
        capture_output=True,
        check=False,
        timeout=timeout_seconds,
        env={"PATH": os.defpath},
    )


@dataclass(frozen=True, slots=True)
class PreparedContainerLaunch:
    """一次容器启动所需的全部内容：引擎argv、非Secret环境，以及只在内存里的Secret。

    由`ContainerCommandBuilder.prepare`产生，交给实际拉起引擎CLI的一方。argv里的环境变量只有名字
    （`--env NAME`），值在启动时经`materialize_environment`放进引擎CLI进程的环境。本对象不拥有
    `secrets`：它由解析Secret的调用方关闭，关闭后本对象不能再取出环境或脱敏值。

    Attributes:
        argv: 完整的引擎命令行，第一项是引擎CLI的绝对路径。
        base_environment: 引擎CLI进程的非Secret环境（只读映射），含受管的代理变量。
        secrets: 已解析的Secret；没有Secret时为None。
        plan_fingerprint: 所依据的Execution Plan指纹。
        profile_digest: 所依据的Sandbox Profile摘要。
        execution_digest: 执行合同摘要；`prepare`收到的只是容器命令时为None。
        container_name: 带执行身份时的容器名，否则为None。
    """

    argv: tuple[str, ...]
    base_environment: Mapping[str, str] = field(repr=False)
    secrets: ResolvedSecretEnvironment | None = field(repr=False)
    plan_fingerprint: Revision
    profile_digest: Revision
    execution_digest: Revision | None = None
    container_name: str | None = None

    def materialize_environment(self) -> dict[str, str]:
        """返回启动引擎CLI进程所用的完整环境：非Secret环境加上Secret明文。

        每次返回新字典；其中有明文，调用方不应记录或持久化。

        Returns:
            非Secret环境与Secret明文合并后的新字典；同名时Secret覆盖非Secret
            值（`build_launch_environment`已保证二者不重名）。没有Secret时只含非Secret环境。

        Raises:
            KernelError: `secret_scope_closed`，Secret作用域已被关闭。
        """
        values = dict(self.base_environment)
        if self.secrets is not None:
            values.update(self.secrets.as_text())
        return values

    def redaction_values(self) -> tuple[bytes, ...]:
        """返回需要从这次执行的输出中抹去的Secret原始字节；没有Secret时为空元组。

        Returns:
            每个Secret值的原始字节；没有Secret时为空元组。

        Raises:
            KernelError: `secret_scope_closed`，Secret作用域已被关闭。
        """
        return () if self.secrets is None else self.secrets.raw_values()


def _file_identity(path: Path) -> tuple[int, ...]:
    """取文件的`stat`身份元组，各项与`executable_identity_digest`所摘要的相同；最后一项是权限位。

    Args:
        path: 文件路径；符号链接按目标取值。

    Returns:
        （设备号，inode，大小，修改时间纳秒，状态变更时间纳秒，`st_mode`）。

    Raises:
        OSError: 文件不存在或无法访问。
    """
    info = path.stat()
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_mode,
    )


def _format_csv_fields(*values: str) -> str:
    """把若干`key=value`片段写成一行CSV，作为`--mount`的参数值；含逗号或引号的路径由CSV规则转义。

    转义防止路径里的逗号被引擎当成字段分隔符，从而注入额外的挂载选项（例如另一个`src=`
    或去掉`readonly`）。

    Args:
        *values: 挂载参数的各个字段，例如`type=bind`、`src=<路径>`、`dst=<路径>`、`readonly`。

    Returns:
        不带行结束符的一行CSV文本。
    """
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(values)
    return output.getvalue()


def _verify_file_identity(path: Path, expected: tuple[int, ...]) -> None:
    """复核文件身份没有变化；已变化或无法访问时报`sandbox_binding_changed`。

    Args:
        path: 引擎CLI的解析后路径。
        expected: 绑定时记录的身份元组（`_file_identity`）。

    Raises:
        KernelError: `sandbox_binding_changed`，身份不同或文件无法访问。
    """
    try:
        if _file_identity(path) != expected:
            raise ValueError
    except (OSError, ValueError):
        raise KernelError("sandbox_binding_changed", "容器引擎绑定已经变化") from None


def _split_command(
    command: ContainerCommandSpec | ContainerExecutionSpec,
) -> tuple[ContainerExecutionSpec | None, ContainerCommandSpec]:
    """把`command`拆成`(执行身份, 容器命令)`。

    `command`是`ContainerExecutionSpec`时，执行身份就是它本身，容器命令取自它的`command`
    字段；`command`是`ContainerCommandSpec`时，执行身份为None，容器命令就是它本身。

    Args:
        command: 容器命令或完整的执行合同。

    Returns:
        （执行合同或`None`，容器命令）。
    """
    if isinstance(command, ContainerExecutionSpec):
        return command, command.command
    return None, command


def _build_stdin_arguments(execution: ContainerExecutionSpec | None) -> tuple[str, ...]:
    """生成stdin参数。

    只有执行身份存在且其进程的`stdin`为`pipe`时才返回`--interactive`，让引擎保持容器的stdin打开；
    其余情况返回空元组，容器不接stdin。

    Args:
        execution: 执行合同；`None`表示只有容器命令。

    Returns:
        `("--interactive",)`或空元组。
    """
    if execution is not None and execution.process.stdin == "pipe":
        return ("--interactive",)
    return ()


def _build_isolation_arguments(profile: ContainerSandboxProfile) -> tuple[str, ...]:
    """生成固定的隔离与资源参数。

    参数依次是：不拉取镜像（本地没有镜像时启动失败）、只读根文件系统、去除全部capability、
    禁止提权（`no-new-privileges`）、不共享IPC，以及取自`profile.limits`的进程数、内存字节数与CPU
    核数上限，最后以`profile.run_as`指定的非root用户运行。

    各项防的误用：`--pull never`使运行时不自动下载镜像，镜像只能是本地已有、按摘要固定的那一份；
    只读根文件系统使命令不能改写镜像里的程序与配置；去除capability与`no-new-privileges`
    使容器内进程不能执行特权内核操作，也不能经setuid程序提权；`--ipc none`
    不与宿主或其他容器共享IPC；进程数、内存与CPU上限防止耗尽宿主资源。

    Args:
        profile: 提供资源上限与运行身份的Sandbox Profile。

    Returns:
        固定顺序的参数元组；CPU核数以`g`格式输出（例如`2`、`0.5`）。
    """
    limits = profile.limits
    return (
        "--pull",
        "never",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--ipc",
        "none",
        "--pids-limit",
        str(limits.pids),
        "--memory",
        str(limits.memory_bytes),
        "--cpus",
        format(limits.cpus, "g"),
        "--user",
        profile.run_as,
    )


def _build_filesystem_arguments(
    profile: ContainerSandboxProfile,
    cwd: str,
    workspace_mount: str,
    dependency_source: Path | None,
) -> tuple[str, ...]:
    """生成工作目录与挂载参数：`--workdir`、Workspace挂载、可选的任务依赖挂载，以及`/tmp`。

    `/tmp`是大小为`profile.limits.tmpfs_bytes`字节的tmpfs，不允许setuid程序与设备文件；
    只有`snapshot`模式允许在`/tmp`里执行程序，原因见函数体里的注释。

    Args:
        profile: 提供Workspace挂载点、Workspace模式与tmpfs大小。
        cwd: 计划里相对Workspace根的工作目录；`.`表示Workspace根本身。
        workspace_mount: Workspace的`--mount`参数值。
        dependency_source: 已核对的任务依赖根宿主目录，挂到容器内固定位置`/harnessix/deps`；
            Profile不挂载任务依赖时为None，此时不生成第二个`--mount`。

    Returns:
        `("--workdir", <目录>, "--mount", <工作区>, [ "--mount", <依赖> ], "--tmpfs", <选项>)`。
    """
    workdir = profile.workspace_path if cwd == "." else f"{profile.workspace_path}/{cwd}"
    if dependency_source is None:
        dependency: tuple[str, ...] = ()
    else:
        dependency_mount = _format_csv_fields(
            "type=bind", f"src={dependency_source}", "dst=/harnessix/deps"
        )
        dependency = ("--mount", dependency_mount)
    tmpfs_size = profile.limits.tmpfs_bytes
    # 快照副本本身可写可执行，`/tmp`再禁止执行并不增加隔离，反而让编译型语言的测试二进制
    # 没有可运行的位置，所以快照模式下`/tmp`不带`noexec`。
    if profile.workspace_mode == "snapshot":
        tmpfs = f"/tmp:rw,nosuid,nodev,size={tmpfs_size}"
    else:
        tmpfs = f"/tmp:rw,noexec,nosuid,nodev,size={tmpfs_size}"
    return ("--workdir", workdir, "--mount", workspace_mount, *dependency, "--tmpfs", tmpfs)


def _build_environment_arguments(
    managed_names: set[str], presets: tuple[tuple[str, str], ...]
) -> list[str]:
    """生成环境变量参数。

    受管变量按名字排序，每个只写`--env NAME`，值由引擎CLI从它自己的进程环境里读取，所以Secret
    的值不会出现在argv里；Profile的环境预设不是Secret，按原有顺序写成`--env NAME=value`。

    Args:
        managed_names: 受管变量名（计划环境、Secret注入目标与代理变量）。
        presets: Profile的环境预设，已按名称排序并通过校验。

    Returns:
        交替排列的`--env`与变量的参数列表；两者都为空时为空列表。
    """
    arguments: list[str] = []
    for name in sorted(managed_names):
        arguments.extend(("--env", name))
    for name, value in presets:
        arguments.extend(("--env", f"{name}={value}"))
    return arguments


def _build_entrypoint_arguments(image: str, argv: tuple[str, ...]) -> tuple[str, ...]:
    """生成argv的结尾：`--entrypoint <argv[0]> <镜像> <argv[1:]...>`。

    `argv[0]`经`--entrypoint`覆盖镜像自带的入口程序，其余元素作为入口程序的参数原样跟在镜像名之后，
    所以容器运行的正是被批准的命令，不经过镜像里定义的入口脚本。

    Args:
        image: 按摘要固定的镜像引用。
        argv: 被批准的容器命令，至少一项。

    Returns:
        参数元组。
    """
    return ("--entrypoint", argv[0], image, *argv[1:])


class _ContainerEngineAccess:
    """引擎CLI的访问基类：拥有固定的CLI身份、资源探测及有界的控制命令IO，不解释执行意图。

    构造时把CLI路径解析为真实文件，并要求它与探测结论里记录的身份一致；
    之后每次运行引擎命令前后都复核文件身份，防止CLI在探测与执行之间被替换成另一个程序
    （替换后的程序可以无视全部隔离参数）。
    """

    def __init__(
        self,
        executable: str | Path,
        probe: ContainerEngineProbe,
        *,
        inspect_runner: InspectRunner = _run_inspect,
    ) -> None:
        """绑定引擎CLI，并核对它仍是探测时的那个文件。

        Args:
            executable: 引擎CLI的绝对路径。
            probe: 此前对同一CLI的探测结论；现在的文件身份必须与其中记录的一致。
            inspect_runner: 执行引擎查询与控制命令的函数；测试用它替换真实引擎。

        Raises:
            KernelError: `sandbox_binding_invalid`，路径不是绝对路径、文件不可执行，
                或文件身份与探测时不同。
        """
        path = Path(executable)
        try:
            if not path.is_absolute():
                raise ValueError
            path = path.resolve(strict=True)
            identity = _file_identity(path)
            if (
                not stat.S_ISREG(identity[-1])
                or not os.access(path, os.X_OK)
                or executable_identity_digest(path) != probe.executable_identity
            ):
                raise ValueError
        except (OSError, ValueError):
            raise KernelError("sandbox_binding_invalid", "容器引擎绑定无效") from None
        self._path = path
        self._identity = identity
        self._engine = probe.engine
        self._version = probe.server_version
        self._capability_digest = probe.digest
        self._inspect_runner = inspect_runner

    def _verify_binding(self) -> None:
        """复核引擎CLI文件自绑定以来没有被替换或改动。"""
        _verify_file_identity(self._path, self._identity)

    def verify_resource_limits(self) -> None:
        """启动前重新证明资源能力；旧Probe不能授权无内存或CPU限制的执行。

        同步执行一条引擎`info`查询（15秒超时），异步调用方应放到线程里运行。

        Raises:
            KernelError: `sandbox_resources_unavailable`（查询失败，或引擎不能证明资源限制可用）；
                `sandbox_binding_changed`（引擎CLI文件已变化）。
        """

        self._verify_binding()
        try:
            completed = self._inspect_runner(
                container_resource_probe_command(self._path, engine=self._engine), 15.0
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            raise KernelError("sandbox_resources_unavailable", "容器引擎资源能力探测失败") from None
        self._verify_binding()
        verify_container_resource_support(self._engine, completed)

    def _run_control(
        self, argv: Sequence[str], timeout_seconds: float
    ) -> subprocess.CompletedProcess[bytes]:
        """执行一条容器生命周期命令，前后各复核一次CLI身份，并拒绝超过64 KiB的输出。

        无法执行、超时或输出异常都报`process_cleanup_failed`；退出码不在这里判断，由调用方处理。

        Args:
            argv: 引擎命令。
            timeout_seconds: 超时，单位秒。

        Returns:
            执行结果；stdout与stderr都是不超过 64 KiB 的字节串。

        Raises:
            KernelError: `process_cleanup_failed`，命令无法执行、超时或输出不是有界字节串；
                `sandbox_binding_changed`，CLI文件已变化。
        """
        self._verify_binding()
        try:
            completed = self._inspect_runner(argv, timeout_seconds)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise KernelError("process_cleanup_failed", "Container生命周期命令失败") from None
        self._verify_binding()
        if (
            type(completed.stdout) is not bytes
            or type(completed.stderr) is not bytes
            or len(completed.stdout) > 64 * 1024
            or len(completed.stderr) > 64 * 1024
        ):
            raise KernelError("process_cleanup_failed", "Container生命周期响应无效")
        return completed


class ContainerCommandBuilder(_ContainerEngineAccess):
    """只生成固定Docker兼容argv；启动和回收由Process Supervisor拥有。

    快照模式的工作区副本位于宿主`snapshot_root/<process_id>`，与容器执行身份同生命周期：
    启动前创建，容器清理时删除。

    实例只保存构造时绑定的不可变信息。各方法都是同步阻塞的（运行引擎CLI或复制目录），
    异步调用方应放到线程里执行。
    """

    def __init__(
        self,
        executable: str | Path,
        probe: ContainerEngineProbe,
        *,
        inspect_runner: InspectRunner = _run_inspect,
        snapshot_root: Path | None = None,
    ) -> None:
        """绑定引擎CLI（要求与失败方式同`_ContainerEngineAccess`），并指定工作区副本的存放位置。

        Args:
            executable: 引擎CLI的绝对路径。
            probe: 此前对同一CLI的探测结论；现在的文件身份必须与其中记录的一致。
            inspect_runner: 执行引擎查询与控制命令的函数；测试用它替换真实引擎。
            snapshot_root: 存放快照模式工作区副本的宿主目录；为None时不能使用快照模式。

        Raises:
            KernelError: `sandbox_binding_invalid`，路径不是绝对路径、文件不可执行，
                或文件身份与探测时不同。
        """
        super().__init__(executable, probe, inspect_runner=inspect_runner)
        self._snapshot_root = None if snapshot_root is None else Path(snapshot_root)

    def snapshot_path(self, execution: ContainerExecutionSpec) -> Path:
        """返回这次执行的工作区副本在宿主上的路径`snapshot_root/<process_id>`；不创建任何东西。

        Args:
            execution: 执行合同，提供`process_id`。

        Returns:
            副本的宿主路径（`process_id`的带连字符写法作为目录名）。

        Raises:
            KernelError: `sandbox_capability_mismatch`，构造时没有提供快照目录。
        """
        if self._snapshot_root is None:
            raise KernelError("sandbox_capability_mismatch", "快照Workspace需要宿主快照目录")
        return self._snapshot_root / str(execution.process.process_id)

    def create_workspace_snapshot(
        self, execution: ContainerExecutionSpec, workspace: Path, run_as: str
    ) -> Path:
        """把工作区写时复制到这次执行的副本位置，并让沙箱用户可写；失败时不留下半成品。

        同一位置已有副本时先删除。快照根目录的权限设为0711：沙箱用户可以穿过它到达自己的副本，
        但不能列出其他执行的副本。授权方式取决于宿主是否以root运行，见`grant_sandbox_write`。

        Args:
            execution: 执行身份，决定副本的目录名。
            workspace: 要复制的真实工作区。
            run_as: Profile里容器进程的`uid:gid`。

        Returns:
            副本的宿主路径。

        Raises:
            KernelError: `sandbox_workspace_invalid`（复制或授权失败，半成品已删除）；
                `sandbox_capability_mismatch`（没有提供快照目录）。
            OSError: 快照根目录无法创建，或旧副本无法删除。
        """

        target = self.snapshot_path(execution)
        assert self._snapshot_root is not None
        self._snapshot_root.mkdir(parents=True, exist_ok=True)
        self._snapshot_root.chmod(0o711)  # 沙箱用户可穿越，不可列举
        self.remove_workspace_snapshot(execution)
        try:
            copy_tree(workspace, target)
            grant_sandbox_write(target, run_as)
        except (OSError, subprocess.SubprocessError):
            self.remove_workspace_snapshot(execution)
            raise KernelError("sandbox_workspace_invalid", "无法创建Workspace快照") from None
        return target

    def remove_workspace_snapshot(self, execution: ContainerExecutionSpec) -> None:
        """删除这次执行的工作区副本；没有配置快照目录或副本不存在时什么也不做。

        副本路径本身是符号链接时只删除链接，不跟随到它指向的目录，
        防止被替换成链接的副本路径让本方法删掉宿主上的其他目录。

        Args:
            execution: 执行合同，决定副本路径。

        Raises:
            OSError: 副本无法删除。
        """
        if self._snapshot_root is None:
            return
        target = self.snapshot_path(execution)
        if target.is_symlink():
            target.unlink()
        elif target.exists():
            shutil.rmtree(target)

    def prepare(
        self,
        plan: ExecutionPlanV2,
        checkpoint: ExecutionApprovalCheckpoint | None,
        profile: ContainerSandboxProfile,
        *,
        workspace: str | Path,
        command: ContainerCommandSpec | ContainerExecutionSpec,
        environment: Mapping[str, str],
        intent_arguments: Mapping[str, JsonValue] | None = None,
        secrets: ResolvedSecretEnvironment | None = None,
        external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None = None,
        egress: ManagedEgressBinding | None = None,
        reattest_network: bool = False,
    ) -> PreparedContainerLaunch:
        """把计划、批准、Profile同现场逐项核对，全部一致才生成这次执行的引擎argv与环境。

        本方法不启动容器。它是执行前的最后一道核对：任何一项与批准时不同都拒绝，而不是按现状执行。

        流程（任一步失败即抛错，不生成启动对象）：
        1. 复核引擎CLI未变；
        2. 确认计划已获批准，或策略允许免批；
        3. 计划的Sandbox绑定、能力证明与网络模式同本引擎和`profile`一致，
           意图参数就是被批准的那一份；
        4. 非Secret环境与Secret注入目标同计划一致；
        5. 工作区内容同计划里的Workspace Snapshot一致，且计划持有工作区根目录的相应权限；
        6. 把网络模式翻译成参数与代理环境，合并出引擎CLI进程的环境，生成工作区挂载；
        7. 按固定顺序拼出argv；
        8. 返回前按需复核内部网络，并再向引擎证明一次资源限制可用。

        生成的argv固定带有：`--rm --init`、只读根文件系统、去除全部capability、
        `no-new-privileges`、不共享IPC、进程数/内存/CPU上限、指定的非root用户、不拉取镜像、
        工作区bind挂载和有大小上限的`/tmp`。环境变量只以名字出现（`--env NAME`），值由引擎CLI
        从自身环境取得；Profile的环境预设不是Secret，直接写成`NAME=value`。

        Args:
            plan: 要执行的计划。
            checkpoint: 批准记录；策略为免批时必须是None。
            profile: 计划所绑定的Sandbox Profile。
            workspace: 宿主上的工作区绝对路径。
            command: 容器命令。传入`ContainerExecutionSpec`时容器带名字与身份标签，
                并在需要时接上stdin；快照模式必须传它。
            environment: 传给容器的非Secret环境，必须与计划绑定的环境相同。
            intent_arguments: 批准时冻结的公开调用参数；为None时以`command`的JSON作为意图参数。
            secrets: 已解析的Secret，注入目标必须与计划的Secret绑定一致；由调用方负责关闭。
            external_roots: 工作区之外的宿主目录及其访问授权；只用于任务依赖挂载。
            egress: 选择性网络模式下已取证的出口绑定；其余模式必须为None。
            reattest_network: 为True时在返回前重新查询内部网络，并要求与`egress`完全相同。

        Returns:
            启动对象；它的argv不含任何Secret的值。

        Raises:
            KernelError: `approval_required`；`sandbox_capability_mismatch`（计划、Profile、
                命令或权限与本引擎不相符）；`execution_plan_stale`（环境或工作区已变化）；
                `secret_binding_mismatch`；`sandbox_environment_invalid`；
                `sandbox_workspace_invalid`；`network_policy_unenforceable`；
                `sandbox_resources_unavailable`；`sandbox_binding_changed`（引擎CLI文件已变化）。
                重新观察工作区时出现的`workspace_*`错误原样传出。
        """
        # 第1、2步：引擎CLI未变，计划已获批准。
        self._verify_binding()
        execution, target_command = _split_command(command)
        if not execution_is_approved(plan, checkpoint):
            raise KernelError("approval_required", "Execution Plan尚未获得有效批准")
        # 第3步：计划绑定与被批准的意图参数。
        approved_arguments = plan_checks.select_approved_arguments(command, intent_arguments)
        self._verify_plan_binding(plan, profile, target_command, approved_arguments)
        # 第4步：环境与Secret绑定；`secret_environment`是Secret的明文，只进入引擎CLI进程的环境。
        checked_environment = plan_checks.verify_plan_environment(plan, environment)
        secret_environment = {} if secrets is None else secrets.as_text()
        plan_checks.verify_secret_bindings(plan, secrets)
        # 第5步：工作区快照与权限；`root`是工作区的真实路径，`dependency_root`是任务依赖根或`None`。
        root, dependency_root = plan_checks.verify_workspace(
            plan, profile, workspace, external_roots
        )
        # 第6步：网络参数、启动环境与工作区挂载。
        network_arguments, proxy_environment = self._network(
            profile.network, profile.egress_gateway_digest, egress
        )
        base_environment, managed_names = plan_checks.build_launch_environment(
            checked_environment, secret_environment, proxy_environment, profile.environment
        )
        workspace_mount = self._build_workspace_mount(profile, root, execution)

        # 第7步：固定顺序的argv。
        arguments = (
            str(self._path),
            "run",
            "--rm",
            "--init",
            *self._container_identity_arguments(execution),
            *_build_stdin_arguments(execution),
            *_build_isolation_arguments(profile),
            *_build_filesystem_arguments(
                profile, plan.workspace.cwd, workspace_mount, dependency_root
            ),
            *_PROCESS_LIMIT_ARGUMENTS,
            *network_arguments,
            *_build_environment_arguments(managed_names, profile.environment),
            *_build_entrypoint_arguments(profile.image, target_command.argv),
        )
        # 第8步：返回前复核网络与资源能力。
        self._verify_launch_capabilities(profile, egress, reattest_network)
        return PreparedContainerLaunch(
            argv=tuple(arguments),
            base_environment=MappingProxyType(base_environment),
            secrets=secrets,
            plan_fingerprint=plan.fingerprint,
            profile_digest=profile.digest,
            execution_digest=None if execution is None else execution.digest,
            container_name=None if execution is None else self.container_name(execution),
        )

    def _verify_plan_binding(
        self,
        plan: ExecutionPlanV2,
        profile: ContainerSandboxProfile,
        target_command: ContainerCommandSpec,
        approved_arguments: dict[str, JsonValue],
    ) -> None:
        """核对计划绑定的正是本引擎、`profile`和被批准的意图参数。

        需要同时成立三组条件：计划的隔离级别是`container_strong`，后端、
        后端版本与能力证明摘要都与本引擎探测时记录的一致；计划的Profile摘要与网络模式、
        容器命令的Profile摘要都与`profile`一致；计划记录的意图参数等于`approved_arguments`。

        Args:
            plan: 要执行的计划。
            profile: 计划所绑定的Sandbox Profile。
            target_command: 要执行的容器命令。
            approved_arguments: 被批准的意图参数。

        Raises:
            KernelError: `sandbox_capability_mismatch`，上述任一项不符。
        """
        sandbox = plan.sandbox
        bound_to_this_engine = (
            sandbox.level == "container_strong"
            and sandbox.backend == self._engine
            and sandbox.backend_version == self._version
            and plan.capabilities.provider_evidence_digest == self._capability_digest
        )
        bound_to_this_profile = (
            sandbox.profile_digest == profile.digest
            and sandbox.network == profile.network.policy.mode
            and target_command.profile_digest == profile.digest
        )
        if (
            not bound_to_this_engine
            or not bound_to_this_profile
            or plan.intent.arguments != approved_arguments
        ):
            raise KernelError("sandbox_capability_mismatch", "Execution Plan与容器后端不匹配")

    def _build_workspace_mount(
        self,
        profile: ContainerSandboxProfile,
        root: Path,
        execution: ContainerExecutionSpec | None,
    ) -> str:
        """生成Workspace的`--mount`参数值。

        `snapshot`模式挂载这次执行的一次性副本（`snapshot_path`），其余模式挂载真实Workspace；
        只有`read_only`模式带`readonly`选项。挂载目标是`profile.workspace_path`。

        Args:
            profile: 提供Workspace模式与挂载点。
            root: 已核对的真实Workspace路径。
            execution: 执行合同；`snapshot`模式必须提供。

        Returns:
            CSV格式的挂载参数值。

        Raises:
            KernelError: `sandbox_capability_mismatch`，`snapshot`模式下没有执行身份，
                或构造时没有提供快照目录。
        """
        if profile.workspace_mode == "snapshot":
            if execution is None:
                raise KernelError("sandbox_capability_mismatch", "快照Workspace需要执行身份")
            mount_source = self.snapshot_path(execution)
        else:
            mount_source = root
        readonly = ("readonly",) if profile.workspace_mode == "read_only" else ()
        return _format_csv_fields(
            "type=bind", f"src={mount_source}", f"dst={profile.workspace_path}", *readonly
        )

    def _verify_launch_capabilities(
        self,
        profile: ContainerSandboxProfile,
        egress: ManagedEgressBinding | None,
        reattest_network: bool,
    ) -> None:
        """在返回启动对象前重新证明选择性网络及所有必需资源机制。

        Args:
            profile: 本次执行的Sandbox Profile。
            egress: 已取证的出口绑定；非选择性网络时为`None`。
            reattest_network: 为真时先复核内部网络。

        Raises:
            KernelError: `network_policy_unenforceable`、`sandbox_resources_unavailable`、
                `sandbox_binding_changed`。
        """

        if reattest_network:
            self._reattest_network(profile, egress)
        self.verify_resource_limits()

    def ensure_container_absent(self, execution: ContainerExecutionSpec) -> None:
        """启动前确认引擎里没有同一执行身份的容器，并删掉同身份遗留的工作区副本。

        Args:
            execution: 即将启动的执行合同。

        Raises:
            KernelError: `process_already_exists`（已有带该process-id
                标签的容器）；`process_cleanup_failed`（无法查询，或查到的容器身份不符）。
            OSError: 遗留副本无法删除。
        """
        if self._container_rows(execution):
            raise KernelError("process_already_exists", "Container执行身份已经存在")
        self.remove_workspace_snapshot(execution)  # 上次崩溃遗留的同身份副本

    def cleanup_container(self, execution: ContainerExecutionSpec) -> Literal["absent", "removed"]:
        """强制删除这次执行的容器并复查它已不存在，然后删除它的工作区副本；可以重复调用。

        容器按`com.harnessix.process-id`标签查找，名字与`execution-spec`标签也都与`execution`
        相符才会删除：标签相同但身份不符的容器不动，直接报错。

        Args:
            execution: 要清理的执行合同。

        Returns:
            `absent`表示本来就没有该容器，`removed`表示已删除并确认。

        Raises:
            KernelError: `process_cleanup_failed`，查询或删除失败、身份不符、
                同一标签下有多个容器，或删除后仍能查到；此时工作区副本保留。
            OSError: 容器已清理但工作区副本无法删除。
        """
        rows = self._container_rows(execution)
        if not rows:
            self.remove_workspace_snapshot(execution)
            return "absent"
        container_id = rows[0]
        completed = self._run_control(
            (str(self._path), "container", "rm", "--force", container_id), 10.0
        )
        if completed.returncode != 0 or self._container_rows(execution):
            raise KernelError("process_cleanup_failed", "Container执行实例无法证明已清理")
        self.remove_workspace_snapshot(execution)
        return "removed"

    def _container_rows(self, execution: ContainerExecutionSpec) -> tuple[str, ...]:
        """查询带这次执行process-id标签的容器（含已停止的），核对身份后返回其ID，至多一个。

        容器名、process-id标签或execution-spec标签任一与`execution`不符，或同一标签下有多个容器，
        都报`process_cleanup_failed`：身份可疑的容器既不当作自己的，也不忽略。

        Args:
            execution: 执行合同。

        Returns:
            没有容器时为空元组，否则是只含一个容器ID的元组。

        Raises:
            KernelError: `process_cleanup_failed`，查询失败或身份不符；
                `sandbox_binding_changed`，CLI文件已变化。
        """
        # 按process-id标签查询（含已停止的容器），每个容器输出固定模板的一行。
        process_id = str(execution.process.process_id)
        completed = self._run_control(
            (
                str(self._path),
                "container",
                "ls",
                "--all",
                "--filter",
                f"label=com.harnessix.process-id={process_id}",
                "--format",
                '{{.ID}}|{{.Names}}|{{.Label "com.harnessix.process-id"}}|'
                '{{.Label "com.harnessix.execution-spec"}}',
            ),
            5.0,
        )
        if completed.returncode != 0:
            raise KernelError("process_cleanup_failed", "Container执行实例无法查询")
        # 同一标签下至多一个容器；每行都必须与本次执行的名字、标签完全一致。
        lines = tuple(line for line in completed.stdout.splitlines() if line)
        if len(lines) > 1:
            raise KernelError("process_cleanup_failed", "Container执行身份存在多个实例")
        identifiers: list[str] = []
        for line in lines:
            match = _CONTAINER_ROW.fullmatch(line)
            if (
                match is None
                or match.group("name").decode() != self.container_name(execution)
                or match.group("process").decode() != process_id
                or match.group("execution").decode() != execution.digest
            ):
                raise KernelError("process_cleanup_failed", "Container执行身份证明无效")
            identifiers.append(match.group("id").decode())
        return tuple(identifiers)

    @staticmethod
    def container_name(execution: ContainerExecutionSpec) -> str:
        """返回这次执行的容器名：`harnessix-process-`加process_id的32位十六进制。

        Args:
            execution: 执行合同。

        Returns:
            容器名，与`_CONTAINER_ROW`里名字的格式一致。
        """
        return f"harnessix-process-{execution.process.process_id.hex}"

    @classmethod
    def _container_identity_arguments(
        cls, execution: ContainerExecutionSpec | None
    ) -> tuple[str, ...]:
        """给带执行身份的容器加上名字与两个身份标签；没有执行身份时不加，名字由引擎自动生成。

        Args:
            execution: 执行合同；`None`表示只有容器命令。

        Returns:
            `--name`与两个`--label`参数，或空元组。
        """
        if execution is None:
            return ()
        return (
            "--name",
            cls.container_name(execution),
            "--label",
            f"com.harnessix.process-id={execution.process.process_id}",
            "--label",
            f"com.harnessix.execution-spec={execution.digest}",
        )

    def _reattest_network(
        self,
        profile: ContainerSandboxProfile,
        egress: ManagedEgressBinding | None,
    ) -> None:
        """重新查询Docker内部网络，确认它与此前取证得到的出口绑定完全相同。

        none与full模式无需复核。选择性模式只支持Docker；查询失败，或网络自取证以来有任何变化
        （标签、驱动、接入的容器），都报`network_policy_unenforceable`。

        Args:
            profile: 本次执行的Sandbox Profile。
            egress: 此前取证的出口绑定。

        Raises:
            KernelError: `network_policy_unenforceable`，见上；`sandbox_binding_changed`，CLI
                文件已变化。
        """
        # 非选择性网络无需复核；选择性网络只支持Docker。
        if profile.network.policy.mode not in {"limited", "restricted"}:
            return
        if self._engine != "docker" or egress is None or profile.egress_gateway_digest is None:
            raise KernelError("network_policy_unenforceable", "当前容器后端不能即时复核受管网络")
        # 重新查询网络，输出必须是有界字节串。
        try:
            completed = self._inspect_runner(
                (str(self._path), "network", "inspect", egress.network_name), 5.0
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            raise KernelError(
                "network_policy_unenforceable", "Docker内部网络即时复核失败"
            ) from None
        if (
            completed.returncode != 0
            or type(completed.stdout) is not bytes
            or type(completed.stderr) is not bytes
            or len(completed.stdout) > 64 * 1024
            or len(completed.stderr) > 64 * 1024
        ):
            raise KernelError("network_policy_unenforceable", "Docker内部网络即时复核失败")
        # 重新取证并与此前的绑定逐字段比较；网络有任何变化摘要都会不同。
        current = attest_internal_network(
            completed.stdout,
            network_name=egress.network_name,
            proxy_port=int(egress.proxy_url.rsplit(":", 1)[1]),
            policy=profile.network,
            gateway_digest=profile.egress_gateway_digest,
        )
        self._verify_binding()
        if current != egress:
            raise KernelError("network_policy_unenforceable", "Docker内部网络证明已经变化")

    @staticmethod
    def _network(
        snapshot: NetworkPolicySnapshot,
        expected_gateway_digest: Revision | None,
        egress: ManagedEgressBinding | None,
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """把网络模式翻译成`--network`参数与受管的代理环境变量。

        none不接任何网络，full接默认bridge，两者都不能带出口绑定。选择性模式接入已取证的内部网络，
        把HTTP_PROXY与HTTPS_PROXY指向出口代理，并把ALL_PROXY与NO_PROXY置空；出口绑定缺失，
        或其策略摘要、网关摘要与快照和Profile不符时报`network_policy_unenforceable`。
        内部网络没有通往外部的路由，容器只能经出口代理访问外部，由出口网关按策略放行。

        Args:
            snapshot: Profile的网络策略快照。
            expected_gateway_digest: Profile记录的出口网关摘要；非选择性模式为`None`。
            egress: 已取证的出口绑定；非选择性模式必须为`None`。

        Returns:
            （`--network`参数，受管代理环境变量）；none与full模式的环境为空字典。

        Raises:
            KernelError: `network_policy_unenforceable`，见上。
        """
        mode = snapshot.policy.mode
        if mode == "none":
            if egress is not None:
                raise KernelError("network_policy_unenforceable", "none模式不能绑定出口网关")
            return ("--network", "none"), {}
        if mode == "full":
            if egress is not None:
                raise KernelError("network_policy_unenforceable", "full模式不能伪装选择性出口")
            return ("--network", "bridge"), {}
        if (
            egress is None
            or egress.policy_digest != snapshot.digest
            or egress.gateway_digest != expected_gateway_digest
            or not egress.network_name.startswith("harnessix-internal-")
            or not egress.proxy_url.startswith("http://harnessix-egress:")
        ):
            raise KernelError("network_policy_unenforceable", "选择性网络缺少匹配的内部网关证明")
        # internal_network_attestation和gateway_digest由生命周期管理器通过Docker inspect
        # 绑定到Plan审计；这里要求非空Revision，避免未证明的普通bridge被静默使用。
        return (
            ("--network", egress.network_name),
            {
                "HTTP_PROXY": egress.proxy_url,
                "HTTPS_PROXY": egress.proxy_url,
                "ALL_PROXY": "",
                "NO_PROXY": "",
            },
        )
