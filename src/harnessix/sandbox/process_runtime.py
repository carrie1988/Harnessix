"""Sandbox与网络隔离：把Sandbox计划装配为统一Process Runtime。

`ContainerProcessRuntime`把`ContainerCommandBuilder`（生成引擎argv、查询与删除容器）同Process
Supervisor（拉起并监督进程、持久化Lease与输出）接在一起：容器里的命令在宿主上就是一个受监督的
引擎CLI进程，超时、取消、输出持久化与崩溃恢复都沿用Supervisor的实现；本模块在此之上保证每次
执行结束后容器与工作区副本已被删除。

本模块自身不持久化任何状态，也不解释命令的输出。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import JsonValue

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import ExecutionApprovalCheckpoint, ExecutionPlanV2
from harnessix.processes.supervision_contracts import (
    ProcessCapabilityProbe,
    ProcessLaunchBinding,
    ProcessLease,
    ProcessSpec,
)
from harnessix.processes.supervision_planner import (
    build_process_launch_binding,
    build_process_spec,
)
from harnessix.processes.supervisor import (
    PosixProcessSupervisor,
    SupervisedProcess,
    WindowsProcessSupervisor,
)
from harnessix.sandbox.container import ContainerCommandBuilder, PreparedContainerLaunch
from harnessix.sandbox.contracts import (
    ContainerExecutionSpec,
    ContainerSandboxProfile,
    ManagedEgressBinding,
)
from harnessix.secrets.provider import ResolvedSecretEnvironment
from harnessix.workspace.contracts import ResourceAccess

# 容器运行时可以搭配的Process Supervisor；两个平台的实现对它来说没有区别。
ProcessSupervisor = PosixProcessSupervisor | WindowsProcessSupervisor


@dataclass(frozen=True, slots=True)
class PreparedSupervisedContainer:
    """`ContainerProcessRuntime.prepare`的结果：一次容器执行在交给Process Supervisor之前的备料。

    Attributes:
        launch: 引擎argv、非Secret环境与Secret引用。
        process: 交给Process Owner的进程规格：argv是完整的引擎命令行，process_id与各项限额
            沿用执行合同里的进程规格。
        binding: 把计划指纹、上面的进程规格与Owner能力绑在一起的启动绑定。
    """

    launch: PreparedContainerLaunch = field(repr=False)
    process: ProcessSpec = field(repr=False)
    binding: ProcessLaunchBinding


class SupervisedContainerProcess:
    """一次运行中容器执行的句柄：操作转发给底层`SupervisedProcess`，并保证结束时清理容器。

    由`ContainerProcessRuntime.start`创建。“清理”指强制删除容器、确认它已不存在并删除工作区副本
    （`ContainerCommandBuilder.cleanup_container`），在`wait`返回或被取消时以及`aclose`时进行。
    清理成功一次后不再重复；多个协程同时触发时由锁保证只做一次；失败时抛出
    `process_cleanup_failed`，下一次触发会重试。
    """

    def __init__(
        self,
        process: SupervisedProcess,
        builder: ContainerCommandBuilder,
        execution: ContainerExecutionSpec,
        launch_argv: tuple[str, ...],
    ) -> None:
        """保存底层进程句柄与清理所需的引擎访问、执行合同；只由`ContainerProcessRuntime.start`
        调用。

        Args:
            process: Process Supervisor返回的底层句柄。
            builder: 用于删除容器与工作区副本的引擎访问对象。
            execution: 这次执行的合同，决定要清理的容器身份与副本路径。
            launch_argv: 实际交给Process Owner的引擎命令行（不含Secret的值）。
        """
        self._process = process
        self._builder = builder
        self._execution = execution
        self._launch_argv = launch_argv
        # 清理锁：多个协程同时触发清理时只有一个真正执行；`_cleaned`为真表示已成功清理过一次。
        self._cleanup_lock = asyncio.Lock()
        self._cleaned = False

    @property
    def lease(self) -> ProcessLease:
        """返回句柄最近一次观察到的Lease；不向Owner刷新。"""
        return self._process.lease

    @property
    def launch_argv(self) -> tuple[str, ...]:
        """返回实际交给Process Owner执行的引擎命令行；其中没有Secret的值。"""
        return self._launch_argv

    async def refresh(self) -> ProcessLease:
        """读取Owner的最新回执并推进Lease，返回更新后的Lease；不触发容器清理。

        Returns:
            推进后的Lease。
        """
        return await self._process.refresh()

    async def send_stdin(self, data: bytes) -> None:
        """向引擎CLI进程的stdin写入一段字节；大小限制与错误同`SupervisedProcess.send_stdin`。

        Args:
            data: 要写入的字节，累计不超过进程规格的`input_bytes`。
        """
        await self._process.send_stdin(data)

    async def close_stdin(self) -> None:
        """关闭引擎CLI进程的stdin。"""
        await self._process.close_stdin()

    async def stop(self) -> None:
        """请求Owner停止引擎CLI进程；不等它结束，也不清理容器，清理由之后的`wait`或`aclose`完成。"""
        await self._process.stop()

    async def output(self, stream: Literal["stdout", "stderr"]) -> bytes:
        """读取Owner已持久化的stdout或stderr前缀；校验与错误同`SupervisedProcess.output`。

        Args:
            stream: `stdout`或`stderr`。

        Returns:
            已持久化的输出前缀（Secret已脱敏）。
        """
        return await self._process.output(stream)

    async def wait(self, cancel: CancelToken | None = None) -> ProcessLease:
        """等到进程进入终态，清理容器后返回终态Lease。

        `cancel`被触发时，底层句柄请求停止并继续等到终态。协程自身被取消时，
        底层句柄同样先停止进程并等到终态，这里再在`shield`保护下完成容器清理，然后重新抛出取消：
        清理必须在`shield`里完成，否则第二次取消会打断清理，留下仍在运行或未删除的容器。

        Args:
            cancel: 取消令牌；`None`表示只在协程被取消时停止。

        Returns:
            终态Lease。

        Raises:
            KernelError: `process_cleanup_failed`，进程已结束但不能证明容器已删除；
                在取消路径上它会取代`CancelledError`。
            asyncio.CancelledError: 协程被取消且清理成功。
        """
        try:
            lease = await self._process.wait(cancel)
        except asyncio.CancelledError:
            await asyncio.shield(self._cleanup())
            raise
        await self._cleanup()
        return lease

    async def aclose(self) -> None:
        """停止仍在运行的进程并等它结束，释放底层句柄，然后清理容器；可以重复调用。"""
        await self._process.aclose()
        await self._cleanup()

    async def _cleanup(self) -> None:
        """在锁内删除容器与工作区副本，成功后记为已清理；失败时不记，留给下一次触发重试。

        清理在线程里运行（`cleanup_container`会同步运行引擎CLI），不阻塞事件循环。

        Raises:
            KernelError: `process_cleanup_failed`，见`ContainerCommandBuilder.cleanup_container`。
        """
        async with self._cleanup_lock:
            if self._cleaned:
                return
            await asyncio.to_thread(self._builder.cleanup_container, self._execution)
            self._cleaned = True


class _ContainerProcessObservation:
    """集中提供Container Owner能力、恢复和只读查询；`ContainerProcessRuntime`
    在此之上增加准备与启动。

    本对象不持久化状态；Lease与输出由Process Supervisor的存储负责。
    """

    # 生成引擎argv、查询与删除容器的引擎访问对象。
    _builder: ContainerCommandBuilder
    # 拉起并监督引擎CLI进程的Process Supervisor（POSIX或Windows实现）。
    _supervisor: ProcessSupervisor

    def __init__(
        self,
        builder: ContainerCommandBuilder,
        supervisor: ProcessSupervisor,
    ) -> None:
        """绑定引擎访问对象与Process Supervisor。

        Args:
            builder: 已绑定引擎CLI身份的命令生成器。
            supervisor: 当前平台的Process Supervisor；它的Owner能力将被执行合同核对。
        """
        self._builder = builder
        self._supervisor = supervisor

    @property
    def capability(self) -> ProcessCapabilityProbe:
        """返回构造时绑定的Process Owner能力证明。"""

        return self._supervisor.capability

    async def reconcile(self, execution: ContainerExecutionSpec) -> ProcessLease:
        """收敛一次没有句柄可用的容器执行：先让Supervisor把Lease推进到终态，再清理容器。

        用于上次运行中断后的恢复。不会重新执行命令；仍未结束的Lease由Supervisor按Owner回执推进，
        等不到终态时标记为`unknown`。

        Args:
            execution: 要收敛的执行合同。

        Returns:
            收敛后的Lease。

        Raises:
            KernelError: `process_lease_not_found`（这次执行从未登记Lease，
                此时也不清理容器）；`process_cleanup_failed`（不能证明容器已删除）。
        """
        lease = await self._supervisor.reconcile(execution.process.process_id)
        await asyncio.to_thread(self._builder.cleanup_container, execution)
        return lease

    def status(self, process_id: UUID) -> ProcessLease:
        """读取Process Ledger中的Lease，不触发恢复、清理或命令重放。

        Args:
            process_id: 进程标识（执行合同里进程规格的`process_id`）。

        Returns:
            Ledger里记录的Lease。
        """

        return self._supervisor.status(process_id)

    async def output(self, process_id: UUID, stream: Literal["stdout", "stderr"]) -> bytes:
        """读取Owner已清洗并持久化的输出前缀。

        Args:
            process_id: 进程标识。
            stream: `stdout`或`stderr`。

        Returns:
            已持久化的输出前缀。
        """

        return await self._supervisor.output(process_id, stream)


class ContainerProcessRuntime(_ContainerProcessObservation):
    """把不可变的容器执行合同物化到同一个Process Owner生命周期里：准备、启动、运行与恢复。

    容器里的命令在宿主上就是一个受监督的引擎CLI进程；本类保证每次执行结束后容器与工作区副本被删除。
    各异步方法把同步的引擎调用放到线程里运行。
    """

    def prepare(
        self,
        plan: ExecutionPlanV2,
        checkpoint: ExecutionApprovalCheckpoint | None,
        profile: ContainerSandboxProfile,
        execution: ContainerExecutionSpec,
        *,
        workspace: str | Path,
        environment: Mapping[str, str],
        intent_arguments: Mapping[str, JsonValue] | None = None,
        secrets: ResolvedSecretEnvironment | None = None,
        external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None = None,
        egress: ManagedEgressBinding | None = None,
    ) -> PreparedSupervisedContainer:
        """核对并物化一次容器执行，得到引擎argv、交给Owner的进程规格与启动绑定；不启动任何东西。

        在`ContainerCommandBuilder.prepare`的全部核对之外，还要求执行合同绑定的就是当前Supervisor
        的Owner能力，并且总是在返回前重新取证选择性网络。同步阻塞（会运行引擎CLI）。

        流程：
        1. 执行合同的Owner能力摘要必须等于当前Supervisor的能力摘要；
        2. 调用`ContainerCommandBuilder.prepare`完成全部核对（`reattest_network=True`）；
        3. 复核启动对象的计划指纹、Profile摘要、执行摘要与容器名都与输入一致；
        4. 用引擎argv替换执行合同里的argv，沿用其余进程限额，生成交给Owner的进程规格；
        5. 生成把计划、进程规格与Owner能力绑在一起的启动绑定。

        Args:
            plan: 要执行的计划。
            checkpoint: 批准记录；策略为免批时为`None`。
            profile: 计划所绑定的Sandbox Profile。
            execution: 容器执行合同。
            workspace: 宿主上的工作区绝对路径。
            environment: 传给容器的非Secret环境，必须与计划绑定的环境相同。
            intent_arguments: 批准时冻结的公开调用参数；`None`时以执行合同的JSON作为意图参数。
            secrets: 已解析的Secret，由调用方负责关闭；`None`表示没有Secret。
            external_roots: 工作区之外的宿主目录及其访问授权；只用于任务依赖挂载。
            egress: 选择性网络模式下已取证的出口绑定；其余模式必须为`None`。

        Returns:
            启动对象、进程规格与启动绑定。

        Raises:
            KernelError: `process_capability_mismatch`（执行合同绑定的不是当前Owner能力，
                或计划的平台与Owner不同）；`sandbox_capability_mismatch`；`process_spec_invalid`；
                `process_binding_invalid`；其余同`ContainerCommandBuilder.prepare`。
        """
        # 第1步：执行合同必须绑定当前Owner能力。
        capability = self._supervisor.capability
        if execution.owner_capability_digest != capability.digest:
            raise KernelError("process_capability_mismatch", "Container未绑定当前Process owner能力")
        # 第2步：全部计划核对，并在返回前重新取证选择性网络。
        launch = self._builder.prepare(
            plan,
            checkpoint,
            profile,
            workspace=workspace,
            command=execution,
            environment=environment,
            intent_arguments=intent_arguments,
            secrets=secrets,
            external_roots=external_roots,
            egress=egress,
            reattest_network=True,
        )
        # 第3步：启动对象必须对应本次计划、Profile与执行合同。
        if (
            launch.plan_fingerprint != plan.fingerprint
            or launch.profile_digest != profile.digest
            or launch.execution_digest != execution.digest
            or launch.container_name != self._builder.container_name(execution)
        ):
            raise KernelError("sandbox_capability_mismatch", "Container物化结果与执行合同不一致")
        # 第4步：用引擎argv替换容器内argv，其余限额沿用执行合同。
        source = execution.process
        process = build_process_spec(
            invocation="argv",
            argv=launch.argv,
            terminal="pipe",
            stdin=source.stdin,
            lifecycle=source.lifecycle,
            timeout_seconds=source.timeout_seconds,
            output_bytes=source.output_bytes,
            input_bytes=source.input_bytes,
            columns=source.columns,
            rows=source.rows,
            process_id=source.process_id,
        )
        # 第5步：启动绑定。
        binding = build_process_launch_binding(
            plan,
            process,
            capability,
            kind="container",
            environment=dict(launch.base_environment),
        )
        return PreparedSupervisedContainer(launch=launch, process=process, binding=binding)

    async def start(
        self,
        plan: ExecutionPlanV2,
        checkpoint: ExecutionApprovalCheckpoint | None,
        profile: ContainerSandboxProfile,
        execution: ContainerExecutionSpec,
        *,
        workspace: str | Path,
        environment: Mapping[str, str],
        intent_arguments: Mapping[str, JsonValue] | None = None,
        secrets: ResolvedSecretEnvironment | None = None,
        external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None = None,
        egress: ManagedEgressBinding | None = None,
    ) -> SupervisedContainerProcess:
        """启动一次容器执行并返回它的句柄。

        流程：
        1. 确认引擎里没有同身份的容器（并删掉遗留的工作区副本）；
        2. `prepare`完成全部核对；
        3. 快照模式下复制工作区（必须在第2步核对之后，复制的是已校验的工作区）；
        4. Process Supervisor登记Lease并拉起引擎CLI。
        第3、4步失败或被取消时，先清理同身份的容器与工作区副本，再抛出原来的错误；
        清理本身失败则抛出清理错误。第1、2步失败时还没有创建任何东西，直接抛错。

        Args:
            plan: 要执行的计划。
            checkpoint: 批准记录；策略为免批时为`None`。
            profile: 计划所绑定的Sandbox Profile。
            execution: 容器执行合同。
            workspace: 宿主上的工作区绝对路径。
            environment: 传给容器的非Secret环境。
            intent_arguments: 批准时冻结的公开调用参数；`None`时以执行合同的JSON作为意图参数。
            secrets: 已解析的Secret；`None`表示没有Secret。
            external_roots: 工作区之外的宿主目录及其访问授权。
            egress: 选择性网络模式下已取证的出口绑定。

        Returns:
            运行中容器的句柄。调用方必须对它`wait`或`aclose`，容器与工作区副本才会被清理。

        Raises:
            KernelError: `process_already_exists`（同身份的容器或Lease已经存在，
                不自动重放）；`sandbox_workspace_invalid`（无法创建工作区副本）；
                `process_launch_failed`；`process_cleanup_failed`；其余同`prepare`与Supervisor
                的`start_prepared`。
        """
        await asyncio.to_thread(self._builder.ensure_container_absent, execution)
        prepared = await asyncio.to_thread(
            self.prepare,
            plan,
            checkpoint,
            profile,
            execution,
            workspace=workspace,
            environment=environment,
            intent_arguments=intent_arguments,
            secrets=secrets,
            external_roots=external_roots,
            egress=egress,
        )
        try:
            if profile.workspace_mode == "snapshot":
                # 先完成计划与工作区校验（prepare），再复制已校验的工作区。
                await asyncio.to_thread(
                    self._builder.create_workspace_snapshot,
                    execution,
                    Path(workspace),
                    profile.run_as,
                )
            process = await self._supervisor.start_prepared(
                plan,
                prepared.process,
                self._supervisor.capability,
                prepared.binding,
                workspace=workspace,
                environment=prepared.launch.base_environment,
                secrets=secrets,
                checkpoint=checkpoint,
                external_roots=external_roots,
            )
        except BaseException:
            await asyncio.to_thread(self._builder.cleanup_container, execution)
            raise
        return SupervisedContainerProcess(process, self._builder, execution, prepared.process.argv)

    async def run(
        self,
        plan: ExecutionPlanV2,
        checkpoint: ExecutionApprovalCheckpoint | None,
        profile: ContainerSandboxProfile,
        execution: ContainerExecutionSpec,
        *,
        workspace: str | Path,
        environment: Mapping[str, str],
        intent_arguments: Mapping[str, JsonValue] | None = None,
        secrets: ResolvedSecretEnvironment | None = None,
        external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None = None,
        egress: ManagedEgressBinding | None = None,
        cancel: CancelToken | None = None,
    ) -> ProcessLease:
        """启动一次容器执行并等到终态，返回终态Lease；返回时容器与工作区副本已清理。

        Args:
            plan: 要执行的计划。
            checkpoint: 批准记录；策略为免批时为`None`。
            profile: 计划所绑定的Sandbox Profile。
            execution: 容器执行合同。
            workspace: 宿主上的工作区绝对路径。
            environment: 传给容器的非Secret环境。
            intent_arguments: 批准时冻结的公开调用参数；`None`时以执行合同的JSON作为意图参数。
            secrets: 已解析的Secret；`None`表示没有Secret。
            external_roots: 工作区之外的宿主目录及其访问授权。
            egress: 选择性网络模式下已取证的出口绑定。
            cancel: 被触发后请求停止进程，仍等到终态才返回；`None`表示不提供取消。

        Returns:
            终态Lease。

        Raises:
            KernelError: 同`start`与`SupervisedContainerProcess.wait`。
        """
        handle = await self.start(
            plan,
            checkpoint,
            profile,
            execution,
            workspace=workspace,
            environment=environment,
            intent_arguments=intent_arguments,
            secrets=secrets,
            external_roots=external_roots,
            egress=egress,
        )
        return await handle.wait(cancel)
