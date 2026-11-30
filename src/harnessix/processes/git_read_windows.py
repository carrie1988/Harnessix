"""Windows固定Git读取：复用持久Process Owner与Job Object，不开放Shell。

POSIX上Git只读命令由`runtime.HostProcessRuntime`直接运行。Windows上每条Git命令改为作为一个受监督
进程运行：现场创建`WindowsProcessSupervisor`，写入一份由宿主自行授权的只读Execution Plan，启动
Owner并等到终态，再把Lease与落盘输出换算成与POSIX相同形状的`ProcessResult`。`WindowsGitReadProcess`
对外的用法与`HostProcessRuntime`一致，`tools/git.py`因此不必区分平台。

状态落在调用方给出的私有状态目录里：`process-owner/`（Lease库与各次运行的目录）和
`execution-plans.db`。产品启动时`reconcile_windows_git_reads`为上次遗留的未结束读取确定结局。

本模块不决定运行哪些Git子命令（参数由`tools/git.py`固定给出），也不解析Git的输出。
"""

from __future__ import annotations

import asyncio
import base64
import os
import time
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Self
from uuid import UUID

from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, PolicyDecisionKind, RiskLevel
from harnessix.execution.contracts import (
    ExecutionIntent,
    ExecutionPlanV2,
    ExecutionPolicyBinding,
    SandboxBindingV2,
    canonical_digest,
)
from harnessix.execution.planner import build_capability_evidence_v2, build_execution_plan_v2
from harnessix.execution.store import SQLiteExecutionPlanStore
from harnessix.processes.contracts import (
    MAX_CAPTURE_BYTES,
    ProcessRequest,
    ProcessResult,
    ProcessStream,
)
from harnessix.processes.git_observation import GitBaselineReadResult, validate_git_result
from harnessix.processes.owner_protocol import OutputRedactionSource
from harnessix.processes.owner_receipt import ProcessOwnerReceiptV2
from harnessix.processes.supervision_contracts import (
    ProcessCapabilityProbe,
    ProcessLease,
    ProcessOutputObservation,
    ProcessSpec,
)
from harnessix.processes.supervision_planner import build_process_spec
from harnessix.processes.supervision_store import SQLiteProcessLeaseStore
from harnessix.processes.supervisor import WindowsProcessSupervisor
from harnessix.processes.supervisor_capabilities import probe_windows_process_capability
from harnessix.tools.contracts import ReadToolError
from harnessix.tools.git_line_endings import probe_environment
from harnessix.workspace.git_windows_binding import pin_windows_git, pin_windows_git_state
from harnessix.workspace.snapshot import capture_workspace_snapshot

# Windows上每条Git命令前固定加上的全局参数：关闭分页、可选锁、颜色、fsmonitor、hooks、全局属性
# 文件和子模块递归（`NUL`是Windows的空设备）。由`tools/git.py`取用。
WINDOWS_GIT_ARGUMENTS = (
    "--no-pager",
    "--no-optional-locks",
    "-c",
    "color.ui=false",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=NUL",
    "-c",
    "core.attributesFile=NUL",
    "-c",
    "submodule.recurse=false",
)


def _environment(
    executable: Path, *, for_delivery: bool = False, user_config: bool = False
) -> dict[str, str]:
    """构造Git子进程的完整环境，不继承宿主环境。

    默认只含系统根、最小PATH（Git所在目录与System32）和一组GIT_*变量，后者关闭全局与系统级
    配置、可选锁、分页器、交互提示、对象替换和全部传输协议。`for_delivery`另外关闭延迟获取；
    `user_config`改为换行设置探测用的环境。

    Args:
        executable: Git可执行文件；它所在的目录放在`PATH`首位。
        for_delivery: 交付基准用的端口，另加`GIT_NO_LAZY_FETCH=1`。
        user_config: 换行设置探测用的端口，交给`probe_environment`改写成能看到系统级与用户级
            配置的环境。

    Returns:
        Git子进程的完整环境（名到值）。
    """
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    isolated = {
        "SystemRoot": system_root,
        "WINDIR": system_root,
        "PATH": os.pathsep.join((str(executable.parent), str(Path(system_root) / "System32"))),
        "LANG": "C",
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": "NUL",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_LITERAL_PATHSPECS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_PAGER": "cat",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_ALLOW_PROTOCOL": "",
        **({"GIT_NO_LAZY_FETCH": "1"} if for_delivery else {}),
    }
    if not user_config:
        return isolated
    # 只供换行设置探测：能看到系统级与用户级配置（tools/git_line_endings）。
    return probe_environment(isolated, windows=True)


def _stream(body: bytes, observation: ProcessOutputObservation, limit: int) -> ProcessStream:
    """把一路落盘输出和Lease里的观察换算成`ProcessStream`：只保留前`limit`字节。

    字节数与摘要沿用脱敏之后的统计，不是进程写出的原始字节。

    Args:
        body: 经Lease核对过的一路落盘输出（脱敏后）。
        observation: Lease里这一路的观察：脱敏后观察字节数、SHA-256与是否读到结尾。
        limit: 保留前缀的字节上限：stdout是`MAX_CAPTURE_BYTES`（1 MiB），stderr是 16 KiB。

    Returns:
        前缀为`body`前`limit`字节、计量取自`observation`的捕获结果；观察字节数多于前缀时
        `truncated`为真。
    """
    prefix = body[:limit]
    return ProcessStream(
        data_base64=base64.b64encode(prefix).decode("ascii"),
        captured_bytes=len(prefix),
        observed_bytes=observation.observed_bytes,
        observed_sha256=observation.sha256,
        truncated=observation.observed_bytes > len(prefix),
        eof=observation.eof,
    )


@dataclass(frozen=True)
class _GitReadConfiguration:
    """一个Git读取端口在构造时冻结的配置，原样交给每次执行。

    Attributes:
        root: Workspace根目录，Git在这里运行。
        executable: Git可执行文件。
        state: 私有状态目录。
        capability: 构造时探测到的Windows Owner能力。
        fingerprint: 端口的绑定指纹；每次执行前重新计算并要求相同。
        output_redaction: 输出落盘前额外要脱敏的原值来源。
        for_delivery: 是否是交付基准用的端口。
        user_config: 是否是换行设置探测用的端口。
    """

    root: Path
    executable: Path
    state: Path
    capability: ProcessCapabilityProbe
    fingerprint: str
    output_redaction: OutputRedactionSource | None
    for_delivery: bool = False
    user_config: bool = False


def _purpose(*, for_delivery: bool, user_config: bool) -> dict[str, str]:
    """进入绑定指纹的用途：交付基准与换行设置探测各自独立绑定，与普通读取互不复用。

    Args:
        for_delivery: 是否是交付基准用的端口；两项同时为真时按交付基准处理。
        user_config: 是否是换行设置探测用的端口。

    Returns:
        交付基准是`{"purpose": "git-delivery-baseline/raw-v2"}`，换行设置探测是
        `{"purpose": "git-user-line-endings/v1"}`，普通读取是空字典（不改变原有指纹）。
    """
    if for_delivery:
        return {"purpose": "git-delivery-baseline/raw-v2"}
    if user_config:
        return {"purpose": "git-user-line-endings/v1"}
    return {}


class WindowsGitReadProcess:
    """只由GitReadRuntime生成固定参数；SQLite Lease与输出存入宿主私有状态。

    用法与`HostProcessRuntime`相同：作为异步上下文管理器进入，核对`binding_fingerprint`，再调用
    `run`。实例只能进入一次，退出上下文后即关闭。它自己不持有进程或数据库连接：每次`run`现场创建
    Supervisor并在返回前关闭。

    Attributes:
        binding_fingerprint: 端口的绑定指纹，覆盖Workspace与Git可执行文件的原生身份、Owner能力、
            状态目录和用途。
    """

    def __init__(
        self,
        root: Path,
        executable: Path,
        state_directory: Path | None,
        output_redaction: OutputRedactionSource | None = None,
        *,
        for_delivery: bool = False,
        user_config: bool = False,
    ) -> None:
        """核对Workspace、Git可执行文件与状态目录，探测Owner能力并计算绑定指纹；不运行Git。

        Args:
            root: Workspace根目录。
            executable: Git可执行文件。
            state_directory: 私有状态目录的绝对路径，不得与Workspace互相包含。
            output_redaction: 输出落盘前额外要脱敏的原值来源。
            for_delivery: 交付基准用的端口；只有它可以调用`run_baseline`。
            user_config: 换行设置探测用的端口，Git能看到系统级与用户级配置。

        Raises:
            KernelError: `product_git_state_required`（没有给出绝对的状态目录）、
                `product_state_overlap`（状态目录与Workspace重叠），以及固定Workspace、可执行文件
                或状态目录、探测Owner能力时的错误。
        """
        # 1. 固定Workspace与Git可执行文件的原生句柄，取原生绑定指纹。
        with pin_windows_git(root, executable) as binding:
            self.binding_fingerprint = binding.fingerprint
        # 2. 状态目录必须是绝对路径，固定其父链，且不能与Workspace互相包含。
        if state_directory is None or not state_directory.is_absolute():
            raise KernelError("product_git_state_required", "Windows Git读取需要私有状态目录")
        with pin_windows_git_state(state_directory):
            state = state_directory.resolve(strict=False)
        if state.is_relative_to(root) or root.is_relative_to(state):
            raise KernelError("product_state_overlap", "Git状态目录不能与Workspace重叠")
        # 3. 探测Owner能力，与原生绑定、路径和用途一起算出端口的绑定指纹。
        capability = probe_windows_process_capability()
        self.binding_fingerprint = canonical_digest(
            {
                "native_binding": self.binding_fingerprint,
                "capability": capability.digest,
                "executable": os.path.normcase(str(executable)),
                "state": os.path.normcase(str(state_directory)),
                **_purpose(for_delivery=for_delivery, user_config=user_config),
            }
        )
        self._configuration = _GitReadConfiguration(
            root,
            executable,
            state_directory,
            capability,
            self.binding_fingerprint,
            output_redaction,
            for_delivery,
            user_config,
        )
        # 退出过上下文；之后`run`以`process_program_denied`拒绝，再次进入以`process_closed`拒绝。
        self._closed = False

    async def __aenter__(self) -> Self:
        """返回端口本身；已关闭的端口拒绝进入。

        Returns:
            端口本身。

        Raises:
            KernelError: `process_closed`，端口已经退出过上下文。
        """
        if self._closed:
            raise KernelError("process_closed", "Git只读端口已关闭")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """退出上下文时把端口标记为关闭；端口不持有进程或连接，没有别的资源要释放。"""
        self._closed = True

    async def run(self, request: ProcessRequest, cancel: CancelToken) -> ProcessResult:
        """运行一条Git命令，返回与POSIX运行时同形状的结果。

        与`HostProcessRuntime.run`不同，这里只有正常退出且退出码为0的读取才返回结果，其余结局
        都以异常报告。返回或抛出前Owner已到终态，Supervisor已关闭。

        Args:
            request: 程序名必须是`git`，超时不超过 5 秒；参数由`tools/git.py`固定给出。
            cancel: 当前Turn的取消令牌。

        Returns:
            正常退出、退出码为 0、两路输出都读到结尾的结果：stdout前缀最多 1 MiB，stderr前缀
            最多 16 KiB，计量是脱敏后的统计，`termination`固定为`none`。

        Raises:
            TurnCancelled: 调用时已取消，或运行中被取消（进程树已终止）。
            ReadToolError: `timeout`、`not_found`（退出码非0）、`io_failed`（其他非正常结束，或
                输出没有读到结尾）。
            KernelError: `process_program_denied`（端口已关闭或程序不是git）、
                `process_budget_exceeded`、`process_binding_changed`（绑定指纹已变化），以及
                Supervisor启动阶段的错误。
        """
        result = await self._drive(request, cancel, baseline=False)
        assert isinstance(result, ProcessResult)
        return result

    async def run_baseline(
        self, request: ProcessRequest, cancel: CancelToken
    ) -> GitBaselineReadResult:
        """运行一条Git命令，并在结果之外带回两路输出脱敏之前的原始观察。

        原始观察取自Owner的v2回执（重新验证MAC并与终态Lease比对），供交付基准证明读到的字节
        数与摘要。其余语义与错误同`run`。

        Args:
            request: 同`run`。
            cancel: 同`run`。

        Returns:
            `run`的结果加上两路原始观察。

        Raises:
            KernelError: `git_baseline_reader_required`，端口不是以`for_delivery`创建的；
                `git_baseline_raw_observation_required`，回执不含原始观察。
        """
        if not self._configuration.for_delivery:
            raise KernelError("git_baseline_reader_required", "Git基准需要固定交付读取端口")
        result = await self._drive(request, cancel, baseline=True)
        assert isinstance(result, GitBaselineReadResult)
        return result

    async def _drive(
        self, request: ProcessRequest, cancel: CancelToken, *, baseline: bool
    ) -> ProcessResult | GitBaselineReadResult:
        """检查请求后在独立任务里执行，并保证取消时先让Owner收到停止、等执行任务结束再抛出。

        流程：
        1. 取消检查点；端口未关闭、程序是`git`、超时不超过 5 秒；
        2. 以一个内部取消令牌`operation`把`_execute_git`启动为独立任务；
        3. 用`cancel.run`等待shield包住的任务：Turn取消（`TurnCancelled`）或调用方任务被取消
           （`CancelledError`）时，置位`operation`（执行任务里的`wait`据此向Owner发停止命令），
           再用`_drain`反复shield等待直到执行任务结束，最后原样抛出。执行任务启动Owner的线程
           不能被打断，所以不直接取消执行任务。

        Args:
            request: Git读取请求。
            cancel: 当前Turn的取消令牌。
            baseline: 为真时执行基准读取，额外取回原始观察。

        Returns:
            `baseline`为假时是`ProcessResult`，为真时是`GitBaselineReadResult`。

        Raises:
            TurnCancelled: 见`run`。
            asyncio.CancelledError: 调用方任务被取消；抛出前执行任务已结束。
            ReadToolError: 见`run`。
            KernelError: 见`run`与`run_baseline`。
        """
        # 1. 准入：任一项不满足都不启动任务。
        cancel.checkpoint()
        if self._closed or request.program != "git":
            raise KernelError("process_program_denied", "Git只读端口不可执行该请求")
        if request.timeout_seconds > 5.0:
            raise KernelError("process_budget_exceeded", "Git读取期限超过宿主上限")
        # 2. `operation`只在本次取消时置位，转达给执行任务里的`handle.wait`。
        operation = CancelToken()
        task = asyncio.create_task(
            _execute_git(self._configuration, request, operation, baseline=baseline)
        )
        try:
            return await cancel.run(asyncio.shield(task))
        except (TurnCancelled, asyncio.CancelledError):
            # 启动线程不接受Task取消。先让Owner接到停机，再排空原任务；
            # 不能在CreateProcess完成前丢失Owner或随后重发命令。
            from harnessix.tools.runtime import _drain

            operation.cancel()
            await _drain(task)
            raise


async def _execute_git(
    config: _GitReadConfiguration,
    request: ProcessRequest,
    cancel: CancelToken,
    *,
    baseline: bool = False,
) -> ProcessResult | GitBaselineReadResult:
    """执行一次Git读取的完整流程。

    全程固定状态目录的父链、Workspace和Git可执行文件的原生句柄，并在开始时重新计算绑定指纹、
    结束前再验证一次绑定。中间依次：创建Supervisor、构建并保存只读Execution Plan、启动Owner、
    等到终态、按Lease核对并读取两路输出、换算成`ProcessResult`。`baseline`为真时再取回原始观察。

    流程与失败去向：
    1. 固定原生句柄并重算绑定指纹，与构造时不同即报`process_binding_changed`，不启动进程；
    2. 打开`process-owner/`下的Supervisor（退出`async with`时关闭，仍在运行的进程以`closed`
       停止）；
    3. 构造环境、ProcessSpec与只读计划，先把计划存入`execution-plans.db`，再启动Owner；
    4. `handle.wait(cancel)`等到终态；`_require_successful_exit`把非正常结局换成读取错误；
    5. 读取两路输出（按Lease核对字节数与摘要），组装并校验`ProcessResult`；
    6. 普通读取：再验证一次原生绑定后返回；基准读取：经原句柄重新认证终态回执，回执必须是v2，
       取出原始观察，再验证绑定后返回。

    Args:
        config: 端口构造时冻结的配置。
        request: 已通过准入检查的Git读取请求。
        cancel: `_drive`的内部取消令牌；置位时`wait`向Owner发停止命令。
        baseline: 为真时额外取回原始观察。

    Returns:
        普通读取是`ProcessResult`；基准读取是`GitBaselineReadResult`。

    Raises:
        KernelError: `process_binding_changed`；`git_baseline_raw_observation_required`；
            Supervisor启动、回执认证、输出核对或绑定验证的错误。
        TurnCancelled: 进程以`cancelled`结束。
        ReadToolError: `timeout`、`io_failed`、`not_found`，见`_require_successful_exit`与
            `validate_git_result`。
    """
    # 本次读取的开始时刻（单调时钟，单位秒），用于结果的`elapsed_seconds`。
    began = time.monotonic()
    with (
        pin_windows_git_state(config.state),
        pin_windows_git(config.root, config.executable) as binding,
    ):
        # 1. 绑定没变才启动进程。
        if _compute_current_binding_fingerprint(config, binding.fingerprint) != config.fingerprint:
            raise KernelError("process_binding_changed", "Git只读绑定已变化")
        # 2～3. 每次读取现场创建Supervisor，先存计划再启动。
        async with WindowsProcessSupervisor(
            config.state / "process-owner", output_redaction=config.output_redaction
        ) as supervisor:
            environment = _environment(
                config.executable,
                for_delivery=config.for_delivery,
                user_config=config.user_config,
            )
            spec = _build_git_process_spec(config, request)
            plan = _git_read_plan(config, spec, environment)
            # 与正式备份共用原Plan/Process目录；不能留下只有Lease摘要的孤立事实。
            with SQLiteExecutionPlanStore(config.state / "execution-plans.db") as plans:
                plans.save_plan(plan)
            handle = await supervisor.start(
                plan,
                spec,
                config.capability,
                workspace=config.root,
                environment=environment,
            )
            # 4. 等到终态，非正常结局换成读取错误。
            lease = await handle.wait(cancel)
            _require_successful_exit(lease)
            # 5. 读取并核对输出；stderr只保留前 16 KiB。
            stdout = await handle.output("stdout")
            stderr = await handle.output("stderr")
            assert lease.pid is not None
            result = ProcessResult(
                pid=lease.pid,
                returncode=0,
                stop_reason="exited",
                termination="none",
                stdout=_stream(stdout, lease.stdout, MAX_CAPTURE_BYTES),
                stderr=_stream(stderr, lease.stderr, 16 * 1024),
                elapsed_seconds=time.monotonic() - began,
            )
            validate_git_result(result)
            # 6. 返回前再验证一次原生绑定，确认读取期间Workspace与Git没有被替换。
            if not baseline:
                binding.verify()
                return result
            # 由原句柄重验MAC、完整Lease事实和接受序号，不从脱敏统计或终态缓存补raw。
            receipt = await handle._terminal_owner_receipt()  # noqa: SLF001
            if not isinstance(receipt, ProcessOwnerReceiptV2):
                raise KernelError(
                    "git_baseline_raw_observation_required", "Git基准需要原始字节观察证明"
                )
            observed = GitBaselineReadResult(result, receipt.raw_stdout, receipt.raw_stderr)
            binding.verify()
            return observed


def _compute_current_binding_fingerprint(config: _GitReadConfiguration, native_binding: str) -> str:
    """按当前固定住的原生句柄重新计算绑定指纹，与构造时记录的`config.fingerprint`比较。

    指纹覆盖原生句柄的指纹、Owner能力摘要、Git可执行文件与状态目录（按Windows规则规范大小写），
    以及这次读取的用途（是否用于交付、是否读取用户配置）；任一项变化都说明绑定已经不是构造时的那份。

    Args:
        config: 端口构造时冻结的配置。
        native_binding: 本次固定住的原生句柄的绑定指纹。

    Returns:
        与构造函数相同算法得到的规范JSON SHA-256（64 位小写十六进制）。
    """
    return canonical_digest(
        {
            "native_binding": native_binding,
            "capability": config.capability.digest,
            "executable": os.path.normcase(str(config.executable)),
            "state": os.path.normcase(str(config.state)),
            **_purpose(for_delivery=config.for_delivery, user_config=config.user_config),
        }
    )


def _build_git_process_spec(config: _GitReadConfiguration, request: ProcessRequest) -> ProcessSpec:
    """构造这次Git读取的ProcessSpec：直接以argv运行固定的Git可执行文件，不经过Shell。

    两路输出合计的落盘预算是`MAX_CAPTURE_BYTES`的 8 倍；用于交付时是 9 倍，与POSIX端
    `tools/git.py`给`HostProcessRuntime`设定的`stop_output_bytes`相同。

    Args:
        config: 端口配置，提供Git可执行文件与是否用于交付。
        request: Git读取请求，提供参数与超时秒数。

    Returns:
        调用方式为`argv`、命令行为`(Git可执行文件, *参数)`的ProcessSpec；其余字段取
        `build_process_spec`的默认值。

    Raises:
        KernelError: `process_spec_invalid`，参数不满足ProcessSpec合同（例如命令行超过上限）。
    """
    return build_process_spec(
        invocation="argv",
        argv=(str(config.executable), *request.arguments),
        timeout_seconds=request.timeout_seconds,
        output_bytes=(9 if config.for_delivery else 8) * MAX_CAPTURE_BYTES,
    )


def _require_successful_exit(lease: ProcessLease) -> None:
    """要求Git进程自行退出且退出码为 0，否则把Lease的结局换算成读取错误。

    按以下顺序判断：被取消时抛出`TurnCancelled`；超时时报`timeout`；不是自行退出（Owner终止、
    启动失败或结局未知）时报`io_failed`；退出码非 0 时报`not_found`。

    Args:
        lease: `wait`返回的终态Lease。

    Raises:
        TurnCancelled: 停止原因是`cancelled`。
        ReadToolError: `timeout`、`io_failed`或`not_found`，条件见上。
    """
    if lease.stop_reason == "cancelled":
        raise TurnCancelled
    if lease.stop_reason == "timeout":
        raise ReadToolError("timeout")
    if lease.state != "exited" or lease.stop_reason != "exited":
        raise ReadToolError("io_failed")
    if lease.returncode != 0:
        raise ReadToolError("not_found")


def _git_read_plan(
    config: _GitReadConfiguration, spec: ProcessSpec, environment: dict[str, str]
) -> ExecutionPlanV2:
    """为一次Git读取构建宿主自行授权的只读Execution Plan。

    宿主授权固定只读查询；与模型任意Process及其审批计划完全分离：来源`builtin`、来源标识
    `harnessix.git_read`、工具`git.read`、效果类别只读、风险低、策略直接允许
    （`git-read/windows-v1`），沙箱级别`host_guarded`（宿主进程，无文件或网络隔离）。
    计划的参数就是ProcessSpec本身，幂等键是Process ID。

    Args:
        config: 端口配置，提供Workspace、Owner能力与绑定指纹。
        spec: 本次读取的ProcessSpec。
        environment: Git子进程的完整环境，写入计划的环境绑定。

    Returns:
        不需要审批即可执行的只读计划。

    Raises:
        KernelError: 捕获Workspace快照或构建计划失败时的错误。
    """
    capability = build_capability_evidence_v2(
        platform="windows",
        provider="windows_git_read_owner",
        provider_version="1",
        sandbox_levels=("host_guarded",),
        network_modes=("full",),
        supports_pty=config.capability.supports_pty,
        supports_background=True,
        supports_process_tree=True,
        provider_evidence_digest=config.capability.digest,
    )
    snapshot = capture_workspace_snapshot(config.root, platform="windows")
    return build_execution_plan_v2(
        ExecutionIntent(
            source="builtin",
            source_id="harnessix.git_read",
            tool="git.read",
            tool_version="1",
            tool_fingerprint=config.fingerprint,
            arguments=spec.model_dump(mode="json", warnings="error"),
            effect_class=EffectClass.READ_ONLY,
            risk_level=RiskLevel.LOW,
            idempotency_key=str(spec.process_id),
        ),
        snapshot,
        environment=environment,
        secrets=(),
        sandbox=SandboxBindingV2(
            level="host_guarded",
            backend="host",
            backend_version="1",
            network="full",
            capability_digest=capability.evidence_digest,
            profile_digest=config.fingerprint,
        ),
        policy=ExecutionPolicyBinding(
            version="git-read/windows-v1",
            decision=PolicyDecisionKind.ALLOW,
            policy_id="git.read.fixed",
            reason_code="fixed_read_only_command",
        ),
        capabilities=capability,
    )


def _git_read_lease(plan: ExecutionPlanV2, lease: ProcessLease) -> bool:
    """判断一份Lease是否属于本模块发起的Git只读查询：计划的来源、工具与效果类别相符且指纹对应。

    Args:
        plan: 按Lease的`plan_id`从计划库读出的计划。
        lease: 待判断的Lease。

    Returns:
        计划来源是`builtin`、来源标识是`harnessix.git_read`、工具是`git.read`、效果类别只读，
        且计划指纹等于Lease记录的计划指纹时为真，否则为假。
    """
    return (
        plan.intent.source == "builtin"
        and plan.intent.source_id == "harnessix.git_read"
        and plan.intent.tool == "git.read"
        and plan.intent.effect_class == EffectClass.READ_ONLY
        and plan.fingerprint == lease.plan_fingerprint
    )


def _reject_uncertain_git_reads(state: Path, plans: SQLiteExecutionPlanStore) -> None:
    """Lease库里存在结局为unknown的Git只读查询时抛出`product_git_recovery_uncertain`。

    这样的Lease不会被本模块修改或删除，所以此后每次调用都会再次拒绝。

    Args:
        state: Git读取的私有状态目录。
        plans: 已打开的计划库（只读）。

    Raises:
        KernelError: `product_git_recovery_uncertain`，存在结局为unknown的Git只读查询；以及
            Lease库或计划库读取、校验失败时的错误。
    """
    # UNKNOWN不能因离开active集合而成为下一次启动的豁免。
    with SQLiteProcessLeaseStore(
        state / "process-owner/process-leases.db", read_only=True
    ) as store:
        rows = store._db.execute(  # noqa: SLF001 - 固定只读查询，随后由原Store验真全部合同
            "SELECT process_id FROM process_leases WHERE state='unknown'"
        )
        for (identity,) in rows:
            lease = store.load(UUID(identity))
            plan = plans.load_plan(lease.plan_id)
            if isinstance(plan, ExecutionPlanV2) and _git_read_lease(plan, lease):
                raise KernelError("product_git_recovery_uncertain", "旧Git只读查询未能验真终结")


async def reconcile_windows_git_reads(state: Path) -> None:
    """产品Root Owner持有后只收敛旧只读Receipt；不重放查询、不控制存储中的PID。

    状态目录里还没有Lease库时直接返回。否则先拒绝已有unknown结局的Git读取，再对每个未结束的Git
    读取Lease调用`reconcile`，要求它们都以exited结束。

    Args:
        state: Git读取的私有状态目录（含`process-owner/`与`execution-plans.db`）。

    Raises:
        KernelError: `product_git_recovery_uncertain`，存在unknown的Git读取，或某个未结束的读取
            没能确认为exited；`product_git_recovery_limit`，未结束的Git读取超过16个（此时不做任
            何收敛）。
    """
    if not (state / "process-owner/process-leases.db").exists():
        return
    with SQLiteExecutionPlanStore(state / "execution-plans.db", read_only=True) as plans:
        _reject_uncertain_git_reads(state, plans)
        async with WindowsProcessSupervisor(state / "process-owner") as supervisor:
            pending = []
            for lease in supervisor.active_leases():
                plan = plans.load_plan(lease.plan_id)
                if isinstance(plan, ExecutionPlanV2) and _git_read_lease(plan, lease):
                    pending.append(lease.process_id)
            if len(pending) > 16:
                raise KernelError("product_git_recovery_limit", "旧Git只读查询超过启动恢复上限")
            for identity in pending:
                observed = await supervisor.reconcile(identity)
                if observed.state != "exited":
                    raise KernelError("product_git_recovery_uncertain", "旧Git只读查询未能验真终结")
