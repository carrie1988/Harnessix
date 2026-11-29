"""Sandbox与网络隔离：准备固定镜像、资源和网络约束的Container进程。"""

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
from harnessix.execution.planner import bind_environment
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
from harnessix.workspace.snapshot import verify_workspace_snapshot

InspectRunner = Callable[[Sequence[str], float], subprocess.CompletedProcess[bytes]]
_CONTAINER_ROW = re.compile(
    rb"^(?P<id>[0-9a-f]{12,64})\|(?P<name>harnessix-process-[0-9a-f]{32})"
    rb"\|(?P<process>[0-9a-f-]{36})\|(?P<execution>[0-9a-f]{64})$"
)
_TASK_DEPENDENCY_LOCATION = re.compile(r"deps_[0-9a-f]{32}")
_TASK_DEPENDENCY_ACCESS: tuple[ResourceAccess, ...] = ("read", "write", "execute")


def _run_inspect(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        argv,
        capture_output=True,
        check=False,
        timeout=timeout,
        env={"PATH": os.defpath},
    )


@dataclass(frozen=True, slots=True)
class PreparedContainerLaunch:
    argv: tuple[str, ...]
    base_environment: Mapping[str, str] = field(repr=False)
    secrets: ResolvedSecretEnvironment | None = field(repr=False)
    plan_fingerprint: Revision
    profile_digest: Revision
    execution_digest: Revision | None = None
    container_name: str | None = None

    def materialize_environment(self) -> dict[str, str]:
        values = dict(self.base_environment)
        if self.secrets is not None:
            values.update(self.secrets.as_text())
        return values

    def redaction_values(self) -> tuple[bytes, ...]:
        return () if self.secrets is None else self.secrets.raw_values()


def _file_identity(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_mode,
    )


def _csv_fields(*values: str) -> str:
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(values)
    return output.getvalue()


def _approved_arguments(
    command: ContainerCommandSpec | ContainerExecutionSpec,
    intent_arguments: Mapping[str, JsonValue] | None,
) -> dict[str, JsonValue]:
    """选择审批时冻结的公共参数，不把派生执行合同误作用户意图。"""

    if intent_arguments is not None:
        return dict(intent_arguments)
    return command.model_dump(mode="json", warnings="error")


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


def _verify_file_identity(path: Path, expected: tuple[int, ...]) -> None:
    try:
        if _file_identity(path) != expected:
            raise ValueError
    except (OSError, ValueError):
        raise KernelError("sandbox_binding_changed", "容器引擎绑定已经变化") from None


def _task_dependency_mount(
    plan: ExecutionPlanV2,
    profile: ContainerSandboxProfile,
    workspace: Path,
    external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None,
) -> str | None:
    """只允许宿主绑定的单一任务依赖根，容器目标不能来自执行意图。"""

    declared = plan.workspace.external_roots
    actual = external_roots or {}
    if not profile.task_dependencies:
        if declared or actual:
            raise KernelError("sandbox_capability_mismatch", "容器Profile未声明任务依赖挂载")
        return None
    if profile.workspace_mode != "read_only" or len(declared) != 1 or len(actual) != 1:
        raise KernelError("sandbox_capability_mismatch", "任务依赖必须绑定单一根和只读Workspace")
    dependency = declared[0]
    if (
        _TASK_DEPENDENCY_LOCATION.fullmatch(dependency.location) is None
        or dependency.access != _TASK_DEPENDENCY_ACCESS
        or set(actual) != {dependency.location}
        or actual[dependency.location][1] != _TASK_DEPENDENCY_ACCESS
    ):
        raise KernelError("sandbox_capability_mismatch", "任务依赖根或访问授权不匹配")
    resources = tuple(item for item in plan.workspace.resources if item.location != "workspace")
    if len(resources) != 3 or {
        (item.location, item.path, item.access, item.kind) for item in resources
    } != {(dependency.location, ".", access, "directory") for access in _TASK_DEPENDENCY_ACCESS}:
        raise KernelError("sandbox_capability_mismatch", "任务依赖根缺少完整目录Permission")
    source = Path(actual[dependency.location][0])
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
    return _csv_fields("type=bind", f"src={source}", "dst=/harnessix/deps")


class _ContainerEngineAccess:
    """拥有固定CLI身份、资源探测及有界控制IO，不解释执行意图。"""

    def __init__(
        self,
        executable: str | Path,
        probe: ContainerEngineProbe,
        *,
        inspect_runner: InspectRunner = _run_inspect,
    ) -> None:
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
        _verify_file_identity(self._path, self._identity)

    def verify_resource_limits(self) -> None:
        """启动前重新证明资源能力；旧Probe不能授权无内存或CPU限制的执行。"""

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
        self, argv: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        self._verify_binding()
        try:
            completed = self._inspect_runner(argv, timeout)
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
    """

    def __init__(
        self,
        executable: str | Path,
        probe: ContainerEngineProbe,
        *,
        inspect_runner: InspectRunner = _run_inspect,
        snapshot_root: Path | None = None,
    ) -> None:
        super().__init__(executable, probe, inspect_runner=inspect_runner)
        self._snapshot_root = None if snapshot_root is None else Path(snapshot_root)

    def snapshot_path(self, execution: ContainerExecutionSpec) -> Path:
        if self._snapshot_root is None:
            raise KernelError("sandbox_capability_mismatch", "快照Workspace需要宿主快照目录")
        return self._snapshot_root / str(execution.process.process_id)

    def create_workspace_snapshot(
        self, execution: ContainerExecutionSpec, workspace: Path, run_as: str
    ) -> Path:
        """写时复制工作区并只授予沙箱用户写权限；失败时不留下半成品。"""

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
        self._verify_binding()
        if isinstance(command, ContainerExecutionSpec):
            execution: ContainerExecutionSpec | None = command
            target_command = command.command
        else:
            execution = None
            target_command = command
        if not execution_is_approved(plan, checkpoint):
            raise KernelError("approval_required", "Execution Plan尚未获得有效批准")
        approved_arguments = _approved_arguments(command, intent_arguments)
        if (
            plan.sandbox.level != "container_strong"
            or plan.sandbox.backend != self._engine
            or plan.sandbox.backend_version != self._version
            or plan.capabilities.provider_evidence_digest != self._capability_digest
            or plan.sandbox.profile_digest != profile.digest
            or plan.sandbox.network != profile.network.policy.mode
            or target_command.profile_digest != profile.digest
            or plan.intent.arguments != approved_arguments
        ):
            raise KernelError("sandbox_capability_mismatch", "Execution Plan与容器后端不匹配")
        checked_environment = _validated_environment(environment)
        if (
            bind_environment(checked_environment, platform=plan.workspace.platform)
            != plan.environment
        ):
            raise KernelError("execution_plan_stale", "容器环境与Execution Plan不一致")
        secret_environment = {} if secrets is None else secrets.as_text()
        comparison = str.casefold if plan.workspace.platform == "windows" else lambda value: value
        actual_secret_bindings = () if secrets is None else secrets.bindings()
        expected_secret_bindings = tuple(
            sorted((binding.target, binding.name, binding.version) for binding in plan.secrets)
        )
        normalized_actual = {
            (comparison(target), name, version) for target, name, version in actual_secret_bindings
        }
        normalized_expected = {
            (comparison(target), name, version)
            for target, name, version in expected_secret_bindings
        }
        if normalized_actual != normalized_expected:
            raise KernelError("secret_binding_mismatch", "Secret注入目标与Execution Plan不一致")
        root = Path(workspace)
        if not root.is_absolute():
            raise KernelError("sandbox_workspace_invalid", "容器Workspace必须是绝对路径")
        dependency_mount = _task_dependency_mount(plan, profile, root, external_roots)
        verify_workspace_snapshot(plan.workspace, root, external_roots=external_roots)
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
        network_arguments, proxy_environment = self._network(
            profile.network, profile.egress_gateway_digest, egress
        )
        overlap = (set(checked_environment) | set(secret_environment)) & set(proxy_environment)
        if overlap:
            raise KernelError("sandbox_environment_invalid", "容器环境覆盖了受管网络配置")
        checked_environment.update(proxy_environment)
        managed_names = set(checked_environment) | set(secret_environment)
        if any(name in managed_names for name, _ in profile.environment):
            raise KernelError("sandbox_environment_invalid", "容器环境预设覆盖了受管变量")
        if profile.workspace_mode == "snapshot":
            if execution is None:
                raise KernelError("sandbox_capability_mismatch", "快照Workspace需要执行身份")
            mount_source = self.snapshot_path(execution)
        else:
            mount_source = root
        mount = _csv_fields(
            "type=bind",
            f"src={mount_source}",
            f"dst={profile.workspace_path}",
            *("readonly",) if profile.workspace_mode == "read_only" else (),
        )
        arguments = [
            str(self._path),
            "run",
            "--rm",
            "--init",
            *self._container_identity_arguments(execution),
            *(
                ("--interactive",)
                if execution is not None and execution.process.stdin == "pipe"
                else ()
            ),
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
            str(profile.limits.pids),
            "--memory",
            str(profile.limits.memory_bytes),
            "--cpus",
            format(profile.limits.cpus, "g"),
            "--user",
            profile.run_as,
            "--workdir",
            (
                profile.workspace_path
                if plan.workspace.cwd == "."
                else f"{profile.workspace_path}/{plan.workspace.cwd}"
            ),
            "--mount",
            mount,
            *(("--mount", dependency_mount) if dependency_mount is not None else ()),
            "--tmpfs",
            # 快照副本本身可写可执行，/tmp再禁执行不增加隔离，却让编译型语言的测试二进制无处运行。
            (
                f"/tmp:rw,nosuid,nodev,size={profile.limits.tmpfs_bytes}"
                if profile.workspace_mode == "snapshot"
                else f"/tmp:rw,noexec,nosuid,nodev,size={profile.limits.tmpfs_bytes}"
            ),
            "--ulimit",
            "nofile=1024:1024",
            "--stop-timeout",
            "5",
            *network_arguments,
        ]
        for name in sorted(set(checked_environment) | set(secret_environment)):
            arguments.extend(("--env", name))
        for name, value in profile.environment:
            arguments.extend(("--env", f"{name}={value}"))
        arguments.extend(
            (
                "--entrypoint",
                target_command.argv[0],
                profile.image,
                *target_command.argv[1:],
            )
        )
        self._verify_launch_capabilities(profile, egress, reattest_network)
        return PreparedContainerLaunch(
            argv=tuple(arguments),
            base_environment=MappingProxyType(checked_environment),
            secrets=secrets,
            plan_fingerprint=plan.fingerprint,
            profile_digest=profile.digest,
            execution_digest=None if execution is None else execution.digest,
            container_name=None if execution is None else self.container_name(execution),
        )

    def _verify_launch_capabilities(
        self,
        profile: ContainerSandboxProfile,
        egress: ManagedEgressBinding | None,
        reattest_network: bool,
    ) -> None:
        """在返回启动对象前重新证明选择性网络及所有必需资源机制。"""

        if reattest_network:
            self._reattest_network(profile, egress)
        self.verify_resource_limits()

    def ensure_container_absent(self, execution: ContainerExecutionSpec) -> None:
        if self._container_rows(execution):
            raise KernelError("process_already_exists", "Container执行身份已经存在")
        self.remove_workspace_snapshot(execution)  # 上次崩溃遗留的同身份副本

    def cleanup_container(self, execution: ContainerExecutionSpec) -> Literal["absent", "removed"]:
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
        return f"harnessix-process-{execution.process.process_id.hex}"

    @classmethod
    def _container_identity_arguments(
        cls, execution: ContainerExecutionSpec | None
    ) -> tuple[str, ...]:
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
        if profile.network.policy.mode not in {"limited", "restricted"}:
            return
        if self._engine != "docker" or egress is None or profile.egress_gateway_digest is None:
            raise KernelError("network_policy_unenforceable", "当前容器后端不能即时复核受管网络")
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
