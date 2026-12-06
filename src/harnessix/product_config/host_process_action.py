"""宿主直接执行的Trusted Action执行器，由原生命令Profile使用（ADR 0121）。

调用方提供参数校验、Route核对与ProcessSpec派生；本模块只负责经Process Owner执行、
从账本对账，以及把终态转换为Router可持久化的结果和与审计摘要绑定的输出。
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast
from uuid import UUID, uuid5

from pydantic import BaseModel, JsonValue

from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.processes.supervision_contracts import ProcessLease, ProcessSpec
from harnessix.processes.supervisor import PosixProcessSupervisor
from harnessix.processes.trusted_output import (
    TrustedProcessOutputDocument,
    build_trusted_process_output,
)
from harnessix.thread.models import Thread, ToolCallContent, Turn
from harnessix.trusted_actions.contracts import (
    ActionExecutionOutcome,
    ActionRoutePlan,
    ActionRouteSnapshot,
)
from harnessix.trusted_actions.router import TrustedActionRouter

# 输出Artifact ID的命名空间；沿用Eval测试Profile的原值，已发布的Artifact ID保持不变。
_ACTION_OUTPUT_NAMESPACE = UUID("4c575932-3fba-4cc6-8bc8-7cdd84796b93")
# 进程不是正常退出时，Lease的停止原因到Action结果错误码的对应。
_STOP_REASON_CODES = {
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
}
# 启动前即可确定失败、不会产生副作用的错误码。
# 只在确认Lease不存在时参考：这些错误都发生在建立Lease、创建进程之前，命令确定没有执行。
_PREFLIGHT_CODES = frozenset(
    {
        "approval_required",
        "execution_environment_denied",
        "execution_plan_stale",
        "process_capability_mismatch",
        "process_spec_invalid",
        "secret_binding_mismatch",
        "workspace_snapshot_changed",
    }
)


@dataclass(frozen=True, slots=True)
class HostProcessBinding:
    """一类宿主进程Action的固定执行绑定。

    nonzero_exit_fails：命令类工具把非零退出码报为失败；测试类工具把它当作需反馈给模型的事实。

    Attributes:
        label: 输出文档里标识这类进程的名称（原生命令用Profile标识）。
        supervisor: 执行与对账所经的Process Owner。
        environment: 命令得到的环境。
        check_arguments: 把Router交来的参数重新按工具合同解码，不符时抛出。
        validate_route: 核对Route的全部安全绑定，不符时抛出。
        process_spec: 由Route与参数派生进程规格；可以带启动前准备，失败按前置失败处理。
        workspace: 由Route得出命令的工作目录。
        public_output: 把输出文档转成给模型的公开输出。
        nonzero_exit_fails: 非零退出码是否算失败。
        preflight_codes: 除通用前置错误码外，该类Action另有的“确定没有执行”的错误码。
    """

    label: str
    supervisor: PosixProcessSupervisor
    environment: Mapping[str, str]
    check_arguments: Callable[[BaseModel], BaseModel]
    validate_route: Callable[[ActionRoutePlan, BaseModel], None]
    process_spec: Callable[[ActionRoutePlan, BaseModel], ProcessSpec]
    workspace: Callable[[ActionRoutePlan], Path]
    public_output: Callable[[TrustedProcessOutputDocument], dict[str, JsonValue]]
    nonzero_exit_fails: bool
    preflight_codes: frozenset[str] = frozenset()


async def _output_document(
    binding: HostProcessBinding, plan_id: UUID
) -> TrustedProcessOutputDocument:
    """从Process Owner的Lease与持久输出重建一次已终结运行的、经摘要校验的输出文档。

    流程：
    1. 读取计划对应的Lease，状态必须是`exited`、`failed`或`unknown`之一；
    2. 并发读取持久化的标准输出与标准错误；
    3. 由Lease与两份输出构建可信输出文档，摘要与Lease记录不一致时报输出损坏。

    Args:
        binding: 这类宿主进程Action的执行绑定，提供Process Owner与输出文档里的名称。
        plan_id: 运行的计划标识，也是Owner里的进程标识。

    Returns:
        经过摘要校验的终态输出文档。

    Raises:
        KernelError: `process_not_terminal`，进程尚未终结；`process_output_corrupt`，输出与
            Lease记录的摘要不一致；以及Owner读取Lease或输出时的错误（例如
            `process_lease_not_found`）。
    """
    lease = binding.supervisor.status(plan_id)
    if lease.state not in {"exited", "failed", "unknown"}:
        raise KernelError("process_not_terminal", "宿主Process尚未形成终态")
    stdout, stderr = await asyncio.gather(
        binding.supervisor.output(plan_id, "stdout"),
        binding.supervisor.output(plan_id, "stderr"),
    )
    try:
        return build_trusted_process_output(binding.label, lease, stdout, stderr)
    except ValueError:
        raise KernelError("process_output_corrupt", "宿主Process输出与Lease不一致") from None


async def _lease_outcome(
    binding: HostProcessBinding,
    lease: ProcessLease,
    *,
    origin: Literal["execution", "recovery"],
) -> ActionExecutionOutcome:
    """把已终结的Lease折算成Action结果；状态或输出查不清时，执行路径报未知，恢复路径交人工。

    判定规则（自上而下第一条成立的生效）：
    1. 无法重建输出文档：执行路径`unknown`、恢复路径`manual_intervention`，错误码
       `process_output_unavailable`，不带输出；
    2. Lease状态`unknown`：同上两种结果，错误码`process_state_unknown`；
    3. Lease状态`failed`：`failed`，`process_launch_failed`；
    4. 正常退出，且退出码为 0 或这类Action不把非零退出算失败：`succeeded`，没有错误码；
    5. 正常退出、退出码非 0 且非零退出算失败：`failed`，`process_nonzero_exit`；
    6. 其他停止原因：`failed`，错误码查`_STOP_REASON_CODES`，表中没有的是`process_failed`。
    第 2～6 条的结果都带公开输出与输出文档JSONL的SHA-256。

    Args:
        binding: 这类宿主进程Action的执行绑定。
        lease: 运行结束后Owner返回的Lease。
        origin: `execution`表示刚执行完，`recovery`表示对账；只影响不确定时给`unknown`
            还是`manual_intervention`。

    Returns:
        交给Router持久化的执行结果。
    """
    try:
        document = await _output_document(binding, lease.process_id)
    except KernelError:
        return ActionExecutionOutcome(
            kind="unknown" if origin == "execution" else "manual_intervention",
            error_code="process_output_unavailable",
        )
    kind: Literal["succeeded", "failed", "unknown", "manual_intervention"]
    if lease.state == "unknown":
        kind = "unknown" if origin == "execution" else "manual_intervention"
        error_code: str | None = "process_state_unknown"
    elif lease.state == "failed":
        kind, error_code = "failed", "process_launch_failed"
    elif lease.stop_reason == "exited" and (
        lease.returncode == 0 or not binding.nonzero_exit_fails
    ):
        kind, error_code = "succeeded", None
    elif lease.stop_reason == "exited":
        kind, error_code = "failed", "process_nonzero_exit"
    else:
        kind = "failed"
        error_code = _STOP_REASON_CODES.get(lease.stop_reason or "unknown", "process_failed")
    body = document.to_jsonl()
    return ActionExecutionOutcome(
        kind=kind,
        output=binding.public_output(document),
        artifact_sha256=hashlib.sha256(body).hexdigest(),
        error_code=error_code,
    )


async def _execution_failure(
    binding: HostProcessBinding,
    plan_id: UUID,
    error: KernelError,
) -> ActionExecutionOutcome:
    """根据可证明的Lease存在性区分前置失败与副作用不确定。

    流程：
    1. 读取计划对应的Lease；读取失败且错误码不是`process_lease_not_found`时，进程状态无从
       得知，结果为`unknown`（`process_state_unavailable`）；
    2. Lease不存在时：运行错误的错误码属于`_PREFLIGHT_CODES`或这类Action的
       `preflight_codes`，结果为`failed`（`process_preflight_failed`），否则为`unknown`
       （`process_effect_unknown`）；
    3. Lease存在时按它的终态折算（见`_lease_outcome`，执行路径）。

    Args:
        binding: 这类宿主进程Action的执行绑定。
        plan_id: 运行的计划标识。
        error: 派生进程规格或经Process Owner运行时抛出的错误。

    Returns:
        交给Router持久化的执行结果。
    """

    try:
        lease = binding.supervisor.status(plan_id)
    except KernelError as missing:
        if missing.code != "process_lease_not_found":
            return ActionExecutionOutcome(kind="unknown", error_code="process_state_unavailable")
        deterministic = error.code in _PREFLIGHT_CODES | binding.preflight_codes
        return ActionExecutionOutcome(
            kind="failed" if deterministic else "unknown",
            error_code="process_preflight_failed" if deterministic else "process_effect_unknown",
        )
    return await _lease_outcome(binding, lease, origin="execution")


class HostProcessActionExecutor:
    """从批准的参数确定性派生ProcessSpec，只经POSIX Process Owner执行。

    每类宿主进程Action一个实例，注册进Trusted Action Router；Router在审批之后调用`execute`，
    恢复时调用`reconcile`。实例只保存构造时的引用，不保存每次调用的状态。

    Attributes:
        binding: 这类Action的固定执行绑定；输出发布器经它取公开输出的转换函数。
    """

    def __init__(self, binding: HostProcessBinding, router: TrustedActionRouter) -> None:
        """绑定一类宿主进程Action；`router`只用来取本次计划的批准检查点。

        Args:
            binding: 这类宿主进程Action的固定执行绑定。
            router: Trusted Action Router。
        """
        self.binding = binding
        self._router = router

    async def execute(
        self,
        route: ActionRoutePlan,
        arguments: BaseModel,
    ) -> ActionExecutionOutcome:
        """实现`TrustedActionExecutor.execute`：核对Route后经Process Owner运行一次命令。

        参数或Route核对不通过时抛出（尚未运行）。之后的领域错误不抛出而是折算成结果：Owner里
        没有这次运行的Lease且错误属于前置错误码时是`failed`，否则效果未知；已有Lease时按
        Lease的终态给出结果。取消照常抛出。

        流程：
        1. 重新解码参数并核对Route的全部安全绑定（失败即抛出，尚未运行）；
        2. 取本计划的批准检查点（Router没有记录时为`None`，交给Owner核对）；
        3. 派生进程规格（可能含启动前准备），经Process Owner运行一次；
        4. 第 3 步出现`KernelError`时按Lease是否存在折算结果（见`_execution_failure`）；
           正常结束时按Lease终态折算。

        Args:
            route: Router已批准的Action Route。
            arguments: Router交来的参数模型，会由`binding.check_arguments`重新解码。

        Returns:
            交给Router持久化的执行结果。

        Raises:
            Exception: `binding.check_arguments`与`binding.validate_route`抛出的任何异常，
                原样传出，此时命令尚未运行。
            asyncio.CancelledError: 运行中被取消。
        """
        binding = self.binding
        # 第 1 步：只读核对，失败时尚未运行。
        checked = binding.check_arguments(arguments)
        binding.validate_route(route, checked)
        checkpoint = self._router.approval(route.execution.plan_id)
        try:
            # 派生ProcessSpec可能需要启动前准备（如原生沙箱），其失败同样按Lease是否存在判定效果。
            spec = binding.process_spec(route, checked)
            lease = await binding.supervisor.run(
                route.execution,
                spec,
                binding.supervisor.capability,
                workspace=binding.workspace(route),
                environment=binding.environment,
                checkpoint=checkpoint,
                intent_arguments=route.invocation.arguments,
            )
        except asyncio.CancelledError:
            raise
        except KernelError as error:
            return await _execution_failure(binding, route.execution.plan_id, error)
        return await _lease_outcome(binding, lease, origin="execution")

    async def reconcile(
        self,
        route: ActionRoutePlan,
        arguments: BaseModel,
    ) -> ActionExecutionOutcome:
        """实现`TrustedActionExecutor.reconcile`：向Process Owner查明一次效果未知的运行。

        不重新执行命令。Owner里没有这次运行的Lease时确定命令从未启动，结果是`failed`；
        对账本身失败时是`manual_intervention`。

        流程：
        1. 重新解码参数并核对Route（失败即抛出）；
        2. 向Process Owner对账计划标识：`process_lease_not_found`时返回`failed`
           （`process_not_started`），其他`KernelError`时返回`manual_intervention`
           （`process_reconciliation_failed`）；
        3. 取得Lease时按终态折算（恢复路径）。

        Args:
            route: 效果未知的那次运行的Action Route。
            arguments: Router交来的参数模型。

        Returns:
            交给Router持久化的对账结果。

        Raises:
            Exception: 第 1 步的参数解码或Route核对抛出的异常，原样传出。
        """
        checked = self.binding.check_arguments(arguments)
        self.binding.validate_route(route, checked)
        try:
            lease = await self.binding.supervisor.reconcile(route.execution.plan_id)
        except KernelError as error:
            if error.code == "process_lease_not_found":
                return ActionExecutionOutcome(kind="failed", error_code="process_not_started")
            return ActionExecutionOutcome(
                kind="manual_intervention",
                error_code="process_reconciliation_failed",
            )
        return await _lease_outcome(self.binding, lease, origin="recovery")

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
        return await _output_document(self.binding, plan_id)


class HostProcessOutputProvider:
    """从Supervisor账本重建正文，发布与Router摘要绑定的Action Output。

    实现`TrustedActionOutputProvider`：Router在一次宿主命令有了终态之后调用`output`，把完整
    输出归档为Artifact，再把公开输出交给模型。与同一类Action的执行器配对创建。
    """

    def __init__(
        self,
        executor: HostProcessActionExecutor,
        artifacts: SQLiteArtifactStore,
        *,
        workspace_scope: str,
    ) -> None:
        """绑定输出的来源与去处：从`executor`重建正文，发布到`artifacts`的`workspace_scope`下。

        Args:
            executor: 同一类Action的执行器，用来重建输出文档并取公开输出的转换函数。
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
        3. 按绑定的`public_output`重建公开输出，核对它的规范摘要等于审计记录的公开输出摘要、
           JSONL的SHA-256等于审计记录的Artifact摘要，任一不符即抛错，不归档；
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
        # 重建结果必须与审计记录逐一相同；0.10.0b1之前审计的v1～v3公开输出不再重建（ADR 0200）。
        public = self._executor.binding.public_output(document)
        if (
            canonical_digest(public) != expected_output_sha256
            or hashlib.sha256(body).hexdigest() != expected_artifact_sha256
        ):
            raise KernelError("trusted_action_output_mismatch", "宿主Process输出与Router审计不一致")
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
