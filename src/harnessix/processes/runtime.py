"""仅限受信宿主的POSIX执行层：把一个登记过的程序作为直接子进程运行一次，并保证它的进程组被回收。

`HostProcessRuntime`不经shell启动程序，只传入宿主给定的环境变量，stdin接到空设备，输出只保留有界
前缀；超时、取消、关闭或输出超限时终止整个进程组，等子进程回收、管道关闭后才返回结果。目前由
Git只读工具在POSIX上使用（`tools/git.py`）。

本模块不负责：判断模型能否运行某条命令（由调用方决定）、沙箱隔离、输出持久化，也不提供跨重启
按PID接管进程的能力——需要这些的命令走受监督进程（`supervisor.py`）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Literal, Self

from pydantic import ValidationError

from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.processes.capture import CaptureProtocol
from harnessix.processes.contracts import ProcessLimits, ProcessRequest, ProcessResult, StopReason
from harnessix.tools.runtime import _drain

# 子进程环境里允许出现的变量名；值由宿主给定，其中的Git变量只由宿主绑定，不接受模型提供的值。
_ALLOWED_ENVIRONMENT_NAMES = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TERM",
        "NO_COLOR",
        # 仅由宿主绑定，不接受模型值；Git只读端口用来关闭用户级配置、
        # 可选锁、分页器和交互提示。
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_LITERAL_PATHSPECS",
        "GIT_OPTIONAL_LOCKS",
        "GIT_PAGER",
        "GIT_TERMINAL_PROMPT",
        # Git交付基准由宿主固定关闭替换、延迟获取和网络协议；不接受模型环境。
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_NO_LAZY_FETCH",
        "GIT_ALLOW_PROTOCOL",
    }
)
# 调用方没有给出环境时使用的最小环境；子进程从不继承本进程的环境。
_DEFAULT_ENVIRONMENT = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}
# 子进程环境的总大小上限：名字与值的UTF-8字节数之和，每个变量另计 2 字节。
_MAX_ENVIRONMENT_BYTES = 8192
# 一个运行时最多登记的程序数。
_MAX_PROGRAMS_COUNT = 32
_REAP_WAIT_SECONDS = 2.0  # 信号被拒绝后，等asyncio回收直接子进程的上限


def _identity(path: Path) -> tuple[int, ...]:
    """返回文件的身份指纹（设备、inode、大小、修改与状态变更时间、模式），用于发现绑定被替换。"""
    info = path.stat()
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_mode,
    )


@dataclass(slots=True)
class _Operation:
    """一次运行的停止开关：记录最先到达的停止原因，并唤醒等待退出的执行任务。"""

    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    reason: StopReason | None = None

    def stop(self, reason: StopReason) -> None:
        """请求停止本次运行；只有第一个原因生效，之后的调用被忽略。"""
        if self.reason is None:
            self.reason = reason
            self.stopped.set()


# 一个登记程序的绑定：解析后的可执行文件路径，以及构造时记录的文件身份（见`_identity`）。
_ProgramBinding = tuple[Path, tuple[int, ...]]


def _validate_limits(limits: ProcessLimits | None) -> ProcessLimits:
    """经JSON往返重新校验上限，返回一份新的`ProcessLimits`；省略时使用默认值。

    往返校验让调用方用`model_construct`等方式绕过校验构造的对象也必须符合合同。

    Raises:
        KernelError: `process_invalid_limits`，上限不符合`ProcessLimits`合同。
    """
    try:
        return ProcessLimits.model_validate_json(
            (limits or ProcessLimits()).model_dump_json(warnings="error")
        )
    except ValueError:
        raise KernelError("process_invalid_limits", "进程资源策略不符合契约") from None


def _validate_environment(environment: Mapping[str, str] | None) -> dict[str, str]:
    """复制并校验子进程的完整环境；省略时使用`_DEFAULT_ENVIRONMENT`。

    要求：变量名都在`_ALLOWED_ENVIRONMENT_NAMES`里；值都是不含NUL的`str`；名字与值的UTF-8字节数
    之和（每个变量另计 2 字节）不超过`_MAX_ENVIRONMENT_BYTES`。

    Raises:
        KernelError: `process_environment_denied`，违反任一项要求，或含无法编码为UTF-8的字符。
        TypeError: `environment`无法复制成字典；复制发生在校验之前，`dict`抛出的错误原样传出。
    """
    checked = dict(_DEFAULT_ENVIRONMENT if environment is None else environment)
    try:
        if (
            not checked.keys() <= _ALLOWED_ENVIRONMENT_NAMES
            or any(type(v) is not str or "\0" in v for v in checked.values())
            or sum(len(k.encode()) + len(v.encode()) + 2 for k, v in checked.items())
            > _MAX_ENVIRONMENT_BYTES
        ):
            raise ValueError
    except (ValueError, TypeError):
        raise KernelError(
            "process_environment_denied", "进程环境不符合宿主允许列表或大小限制"
        ) from None
    return checked


def _bind_cwd_and_programs(
    cwd: str | Path, programs: Mapping[str, str | Path]
) -> tuple[Path, tuple[int, ...], dict[str, _ProgramBinding]]:
    """解析工作目录与各程序的可执行文件，记录它们的身份，供每次运行前核对。

    要求：`cwd`是绝对路径，解析后是已存在的目录；`programs`有 1 到`_MAX_PROGRAMS_COUNT`项，每项见
    `_bind_program`。工作目录只记录设备号与inode（目录内容变化不算替换），可执行文件记录完整身份。

    Returns:
        `(解析后的工作目录, 工作目录的(设备号, inode), 程序名 → 程序绑定)`，程序按`programs`的顺序。

    Raises:
        KernelError: `process_binding_invalid`，任一项要求不满足，或路径无法解析、访问。
    """
    try:
        if not Path(cwd).is_absolute() or not 1 <= len(programs) <= _MAX_PROGRAMS_COUNT:
            raise ValueError
        resolved_cwd = Path(cwd).resolve(strict=True)
        if not resolved_cwd.is_dir():
            raise ValueError
        cwd_identity = _identity(resolved_cwd)[:2]
        bound_programs = {name: _bind_program(name, value) for name, value in programs.items()}
    except (OSError, ValueError, TypeError, RuntimeError):
        raise KernelError("process_binding_invalid", "cwd或可执行文件绑定无效") from None
    return resolved_cwd, cwd_identity, bound_programs


def _bind_program(name: str, executable: str | Path) -> _ProgramBinding:
    """校验一个程序名与它的可执行文件，返回解析后的路径与文件身份。

    程序名必须是`ProcessRequest`接受的名字；可执行文件必须是绝对路径，解析符号链接后是本用户
    可执行的普通文件。

    Raises:
        ValueError: 程序名无效（`pydantic.ValidationError`），或可执行文件不符合要求。
        OSError: 路径不存在或无法访问。
    """
    ProcessRequest(program=name)
    if not Path(executable).is_absolute():
        raise ValueError
    path = Path(executable).resolve(strict=True)
    identity = _identity(path)
    if not stat.S_ISREG(identity[-1]) or not os.access(path, os.X_OK):
        raise ValueError
    return path, identity


def _compute_binding_fingerprint(
    cwd: Path,
    cwd_identity: tuple[int, ...],
    programs: dict[str, _ProgramBinding],
    environment: dict[str, str],
    limits: ProcessLimits,
) -> str:
    """计算宿主绑定摘要：工作目录、程序绑定、环境与上限的规范JSON（键排序、无空白）的SHA-256。

    审批工具版本使用这个摘要；任一项绑定变化（包括可执行文件被替换后重新构造）摘要都会不同。
    """
    payload = {
        "implementation": "host-process-runtime/v1",
        "cwd": str(cwd),
        "cwd_identity": cwd_identity,
        "programs": {
            name: {"path": str(path), "identity": identity}
            for name, (path, identity) in sorted(programs.items())
        },
        "environment": environment,
        "limits": limits.model_dump(mode="json"),
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class HostProcessRuntime:
    """在固定工作目录里一次运行一个登记程序的宿主运行时。

    构造时冻结工作目录、各程序可执行文件的身份、环境和上限；每次运行前重新核对身份，文件被替换
    即拒绝启动。同一时刻只允许一次运行，第二个调用立即以`process_busy`失败，不排队。

    所有权：每个子进程在自己的会话与进程组里启动，运行时负责在返回前终止并回收整个组；它不保存
    任何跨进程状态。若无法确认进程组已被清理，运行时把自己置为关闭，拒绝后续运行。

    用作异步上下文管理器时，退出即调用`aclose`。实例绑定一个事件循环，不跨线程使用。
    """

    def __init__(
        self,
        cwd: str | Path,
        programs: Mapping[str, str | Path],
        *,
        environment: Mapping[str, str] | None = None,
        limits: ProcessLimits | None = None,
    ) -> None:
        """冻结工作目录、程序绑定、环境与上限；不启动任何进程。

        Args:
            cwd: 子进程的工作目录，必须是已存在目录的绝对路径。
            programs: 程序名到可执行文件绝对路径的映射，1到32项；文件必须是可执行的普通文件。
            environment: 子进程的完整环境。变量名必须在允许列表内，名值合计不超过8192字节；
                省略时使用最小默认环境。
            limits: 超时、捕获与终止的上限；省略时使用`ProcessLimits`的默认值。

        Raises:
            KernelError: `process_platform_unsupported`（不是POSIX）、`process_invalid_limits`、
                `process_environment_denied`、`process_binding_invalid`（目录或可执行文件无效）。
        """
        if os.name != "posix":
            raise KernelError("process_platform_unsupported", "宿主进程当前仅支持POSIX")
        self._limits = _validate_limits(limits)
        self._environment = _validate_environment(environment)
        self._cwd, self._cwd_identity, self._programs = _bind_cwd_and_programs(cwd, programs)
        self._closed = False
        self._active: tuple[_Operation, asyncio.Task[ProcessResult]] | None = None
        self._binding_fingerprint = _compute_binding_fingerprint(
            self._cwd, self._cwd_identity, self._programs, self._environment, self._limits
        )

    @property
    def binding_fingerprint(self) -> str:
        """审批工具版本使用的宿主绑定摘要；不暴露环境值或可执行参数。"""
        return self._binding_fingerprint

    @property
    def workspace_root(self) -> Path:
        """子进程的工作目录（已解析符号链接）。"""
        return self._cwd

    @property
    def program_names(self) -> frozenset[str]:
        """可以在请求里使用的程序名。"""
        return frozenset(self._programs)

    @property
    def max_timeout_seconds(self) -> float:
        """单次请求可以声明的最长超时。"""
        return self._limits.max_timeout_seconds

    async def __aenter__(self) -> Self:
        if self._closed:
            raise KernelError("process_closed", "进程宿主已关闭")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """关闭运行时：拒绝新的运行，并停止正在进行的那一次、等它的进程组回收完毕。

        被停止的运行由原`run`调用返回，停止原因为`closed`；它的错误也只在那里交付，这里不重复
        抛出。可重复调用。本调用自身被取消时，仍先等回收完成再抛出`CancelledError`。
        """
        self._closed = True
        if self._active is None:
            return
        operation, task = self._active
        operation.stop("closed")
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await _drain(task)
            raise
        except Exception:
            # 错误由原run调用交付，关闭不重复输出命令/原始异常。
            pass

    async def run(self, request: ProcessRequest, cancel: CancelToken) -> ProcessResult:
        """运行一个登记程序，等它的进程组结束、输出管道关闭后返回结果。

        截止时间从本调用开始计，不因等待而刷新。进程启动后发生的超时、取消、关闭和输出超限都不
        抛出异常，而是终止进程组并在结果的`stop_reason`里说明；返回前子进程已被回收。

        Args:
            request: 程序名、参数与超时；程序名必须已登记，超时不得超过运行时上限。
            cancel: 当前Turn的取消令牌。

        Returns:
            退出码、停止原因、终止方式和两路输出的有界前缀。

        Raises:
            TurnCancelled: 调用时已经取消，或取消发生在进程启动之前。
            KernelError: `process_closed`、`process_busy`、`process_invalid_arguments`、
                `process_program_denied`、`process_budget_exceeded`（超时超过上限）、
                `process_binding_changed`（工作目录或可执行文件已被替换）、`process_timeout`
                （启动前截止时间已耗尽）、`process_launch_failed`。
            asyncio.CancelledError: 调用方任务被取消；抛出前进程组已终止并回收。
        """
        cancel.checkpoint()
        if self._closed:
            raise KernelError("process_closed", "进程宿主已关闭")
        if self._active is not None:
            raise KernelError("process_busy", "进程宿主忙；未隐式排队或刷新截止时间")
        try:
            request = ProcessRequest.model_validate_json(request.model_dump_json(warnings="error"))
        except (ValidationError, ValueError):
            raise KernelError("process_invalid_arguments", "进程请求不符合契约") from None
        if request.program not in self._programs:
            raise KernelError("process_program_denied", "程序不在宿主绑定表内")
        if request.timeout_seconds > self._limits.max_timeout_seconds:
            raise KernelError("process_budget_exceeded", "请求超时超过宿主上限")
        started = asyncio.get_running_loop().time()
        operation = _Operation()
        task = asyncio.create_task(self._execute(request, operation, started))
        self._active = operation, task
        try:
            return await cancel.run(asyncio.shield(task))
        except TurnCancelled:
            operation.stop("cancelled")
            await _drain(task)
            return task.result()
        except asyncio.CancelledError:
            operation.stop("cancelled")
            await _drain(task)
            raise
        finally:
            self._active = None

    def _check_binding(self, program: str) -> Path:
        """启动前核对工作目录与可执行文件的身份仍是构造时冻结的那一份，返回可执行文件路径。"""
        path, expected = self._programs[program]
        try:
            if _identity(self._cwd)[:2] != self._cwd_identity or _identity(path) != expected:
                raise ValueError
        except (OSError, ValueError):
            raise KernelError(
                "process_binding_changed", "cwd或程序身份已变化；未启动进程"
            ) from None
        return path

    async def _execute(
        self, request: ProcessRequest, operation: _Operation, started: float
    ) -> ProcessResult:
        """启动子进程，等到退出、停止请求或截止时间三者之一，然后结算进程组并组装结果。

        作为独立任务运行并被`run`用`shield`保护：调用方被取消时本任务继续，直到进程组回收完毕。
        """
        loop = asyncio.get_running_loop()
        deadline = started + request.timeout_seconds
        if operation.reason is not None:
            raise TurnCancelled
        executable = self._check_binding(request.program)
        if loop.time() >= deadline:
            raise KernelError("process_timeout", "启动前截止时间已耗尽")
        capture = CaptureProtocol(self._limits, operation.stop)
        try:
            transport, _ = await loop.subprocess_exec(
                lambda: capture,
                str(executable),
                *request.arguments,
                cwd=self._cwd,
                env=self._environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                close_fds=True,
                start_new_session=True,
            )
        except (OSError, ValueError):
            raise KernelError(
                "process_launch_failed", "进程启动失败；未记录原始参数或异常"
            ) from None
        stopper = asyncio.create_task(operation.stopped.wait())
        try:
            waiters: set[asyncio.Future[None] | asyncio.Task[bool]] = {capture.exited, stopper}
            done, _ = await asyncio.wait(
                waiters,
                timeout=max(0, deadline - loop.time()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                operation.stop("timeout")
        finally:
            stopper.cancel()
            await asyncio.gather(stopper, return_exceptions=True)
            termination = await self._settle(transport, capture)
        code = transport.get_returncode()
        assert code is not None  # process_exited在asyncio回收直接子进程之后通知。
        if termination == "failed":
            self._closed = True
        return ProcessResult(
            pid=transport.get_pid(),
            returncode=code,
            stop_reason="cleanup_failed"
            if termination == "failed"
            else operation.reason or "exited",
            termination=termination,
            stdout=capture.streams[1].result(),
            stderr=capture.streams[2].result(),
            elapsed_seconds=loop.time() - started,
        )

    @staticmethod
    def _group_exists(pid: int) -> bool:
        """探测进程组是否还有成员；探测被系统拒绝时按仍存在处理。"""
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True

    @staticmethod
    def _signal(pid: int, number: int) -> bool:
        """向进程组发信号；组已不存在也算成功，只有信号被系统拒绝才返回假。"""
        try:
            os.killpg(pid, number)
        except ProcessLookupError:
            pass
        except OSError:
            return False
        return True

    async def _signal_group(self, pid: int, number: int, exited: asyncio.Future[None]) -> bool:
        """向进程组发信号；被拒绝时等直接子进程回收后再试一次。

        macOS对只剩未回收僵尸的进程组，killpg（含探测信号0）返回EPERM而不是ESRCH（同
        posix_owner._signal_group）。asyncio在自己的线程里回收子进程，这里不能poll，只能等
        process_exited；回收后组内若无其他成员，killpg按ESRCH报告组已不存在。
        """

        if self._signal(pid, number):
            return True
        try:
            await asyncio.wait_for(asyncio.shield(exited), _REAP_WAIT_SECONDS)
        except TimeoutError:
            return False
        return self._signal(pid, number)

    async def _settle(
        self, transport: asyncio.SubprocessTransport, capture: CaptureProtocol
    ) -> Literal["none", "term", "kill", "failed"]:
        """结束进程组并等子进程回收、管道关闭，返回所用的终止方式。

        进程组还在时先发SIGTERM，等宽限期后仍在则发SIGKILL；`failed`表示有信号被系统拒绝，
        无法确认组已清理。进程已退出后管道在`pipe_drain_seconds`内没有自行关闭就强制关闭。
        """
        pid = transport.get_pid()
        termination: Literal["none", "term", "kill", "failed"] = "none"
        if self._group_exists(pid):
            sent = await self._signal_group(pid, signal.SIGTERM, capture.exited)
            termination = "term" if sent else "failed"
            await asyncio.sleep(self._limits.terminate_grace_seconds)
            if self._group_exists(pid):
                killed = await self._signal_group(pid, signal.SIGKILL, capture.exited)
                termination = "kill" if killed and termination != "failed" else "failed"
        if not capture.exited.done() and termination == "failed":
            try:
                os.killpg(pid, signal.SIGKILL)  # 失败后备只发原组信号，不经Popen.poll或裸PID控制。
            except ProcessLookupError:
                pass
            except OSError:
                termination = "failed"
        # 不取消wait/reap；不可中断的内核状态没有Python级硬实时保证。
        await capture.exited
        try:
            await asyncio.wait_for(asyncio.shield(capture.closed), self._limits.pipe_drain_seconds)
        except TimeoutError:
            capture.close_pipes()
        finally:
            transport.close()
        await capture.closed
        return termination
