"""受监督进程：跨平台启动、控制、恢复并回收独立Process Owner。

Supervisor运行在宿主进程里。每次启动的顺序固定：核对审批与Owner能力 → 写入prepared Lease → 创建Run
目录 → Lease进入starting → 启动（或取用待命的）Owner并交付Start帧 → 轮询签名回执并据此推进Lease。
目标进程由Owner拥有；Supervisor只持有控制管道写端和Owner子进程句柄，从不按PID向目标进程发信号。

崩溃与恢复：Lease与回执都在磁盘上。宿主重启后`reconcile`只依据这两者判断结局——旧宿主的控制管道
已随它关闭，Owner会以`host_lost`终止进程并留下终态回执；等不到回执时Lease记为`unknown`，不猜测进程
是否还在。同一个Process ID只能启动一次：Lease已经存在即拒绝，不自动重放。

本模块不负责：构建Spec、启动绑定与Lease初值（`supervision_planner.py`），Lease的存储与迁移规则
（`supervision_store.py`），Owner一侧的行为（`posix_owner.py`、`windows_owner.py`），以及沙箱。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Literal, Self
from uuid import UUID

from pydantic import JsonValue, ValidationError

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import (
    ExecutionApprovalCheckpoint,
    ExecutionPlanV2,
    execution_is_approved,
)
from harnessix.processes.owner_protocol import (
    OutputRedactionSource,
    ProcessOwnerCommand,
    ProcessOwnerStart,
    protected_owner_start,
)
from harnessix.processes.owner_receipt import OwnerReceipt, read_owner_receipt
from harnessix.processes.owner_standby import (
    OwnerStandby,
    deliver_owner_start,
    spawn_posix_owner,
    spawn_standby_owner,
)
from harnessix.processes.receipt_polling import receipt_poll_delays
from harnessix.processes.receipt_projection import (
    lease_changes_from_receipt,
    read_terminal_owner_receipt,
)
from harnessix.processes.state_directory import _create_run_directory, _safe_state_root
from harnessix.processes.supervision_contracts import (
    ProcessCapabilityProbe,
    ProcessLaunchBinding,
    ProcessLease,
    ProcessSpec,
)
from harnessix.processes.supervision_planner import (
    build_host_process_binding as _host_binding,
)
from harnessix.processes.supervision_planner import (
    materialize_owner_environment,
    prepare_process_lease,
)
from harnessix.processes.supervision_store import SQLiteProcessLeaseStore
from harnessix.processes.supervisor_capabilities import (
    probe_posix_process_capability,
    probe_windows_process_capability,
)
from harnessix.secrets.provider import ResolvedSecretEnvironment
from harnessix.workspace.contracts import ResourceAccess
from harnessix.workspace.snapshot import verify_workspace_snapshot

# Lease的三个终态：`exited`（进程已结束且清理得到确认）、`failed`（目标进程没能启动）、
# `unknown`（无法确认进程是否仍在运行或已被清理）。进入终态后不再读取回执，也不再下发控制帧。
_TERMINAL_STATES = frozenset({"exited", "failed", "unknown"})
# 串行化Windows上Owner的启动：启动期间控制管道句柄被临时设为可继承。持有这把锁，同一宿主里并发
# 启动的另一个Owner就不会在这个窗口里继承到本次的控制管道句柄。
_WINDOWS_SPAWN_LOCK = threading.Lock()


def _validated_lease(lease: ProcessLease, **changes: object) -> ProcessLease:
    """返回应用了`changes`的新Lease，并按合同重新校验。

    `model_copy`不运行校验器，所以先序列化为JSON再按`ProcessLease`解析一次，让字段约束与跨字段
    校验器（例如终态必须带`finished_at`与`stop_reason`）全部重新执行。只构造新对象，不写库。

    Args:
        lease: 当前Lease快照，调用方保证它本身合法。
        **changes: 要替换的字段名到新值的映射，例如`state`、`sequence`、`finished_at`、
            `stop_reason`；字段名必须是`ProcessLease`的字段。

    Returns:
        应用了`changes`且通过合同校验的新Lease；`lease`本身不变。

    Raises:
        KernelError: `process_lease_invalid`，新值不满足`ProcessLease`的合同。
    """
    candidate = lease.model_copy(update=changes)
    try:
        return ProcessLease.model_validate_json(candidate.model_dump_json(warnings="error"))
    except (ValidationError, ValueError, TypeError):
        raise KernelError("process_lease_invalid", "Process Lease状态事实无效") from None


def _materialize_argv(spec: ProcessSpec) -> tuple[str, ...]:
    """把Spec变成POSIX上实际执行的命令行：argv原样使用，`posix_sh`交给`/bin/sh -c`。

    Args:
        spec: 要运行的进程；`invocation`为`posix_sh`时合同保证`shell_source`不是`None`。

    Returns:
        交给Owner的`argv`：调用方式是`argv`时就是`spec.argv`；是`posix_sh`时是
        `("/bin/sh", "-c", shell_source)`。

    Raises:
        KernelError: `process_capability_mismatch`，调用方式是`cmd`或`powershell`，POSIX
            Owner不支持。
    """
    if spec.invocation == "argv":
        return spec.argv
    if spec.invocation == "posix_sh":
        assert spec.shell_source is not None
        return ("/bin/sh", "-c", spec.shell_source)
    raise KernelError("process_capability_mismatch", "当前POSIX owner不支持该调用模式")


class SupervisedProcess:
    """一个受监督进程在宿主一侧的句柄：读取回执推进Lease，并经控制管道向Owner下发命令。

    由Supervisor启动进程时创建的句柄持有控制管道写端和Owner子进程，可以写stdin、调整终端尺寸和
    停止进程。恢复或只读查询时创建的句柄两者都没有，只能`refresh`与`output`；它上面的控制调用
    以`process_not_owned`失败。

    `_lock`串行化同一句柄上的回执读取、Lease迁移和控制帧写入。Lease进入终态时控制管道随即关闭；
    Owner子进程在`wait`正常返回前回收。句柄绑定创建它的事件循环。

    Lease状态在本句柄上的迁移：`starting`→`running`/`failed`/`exited`/`unknown`（按回执），
    `running`→`stopping`（`stop`），`running`/`stopping`→`exited`/`unknown`（按回执），
    `running`→`running`与`stopping`→`stopping`（运行中的回执只更新输出进度），
    任一非终态→`unknown`（Owner已退出而回执缺失或不是终态）。每次迁移都经`store.transition`
    做CAS：库里的当前记录必须等于本句柄持有的快照，否则抛`process_lease_stale`。
    """

    def __init__(
        self,
        store: SQLiteProcessLeaseStore,
        lease: ProcessLease,
        run_directory: Path,
        owner_identity: str | None,
        *,
        control_fd: int | None = None,
        owner: subprocess.Popen[bytes] | None = None,
    ) -> None:
        """绑定一份已落盘的Lease及其Run目录；不启动任何东西。

        Args:
            store: Lease库；句柄经它提交每次迁移，但不负责关闭它。
            lease: 当前Lease快照。
            run_directory: 回执与输出文件所在的Run目录。
            owner_identity: 期望的Owner实例标识；为`None`时采用第一份通过验证的回执里的标识。
            control_fd: 控制管道写端，句柄接管并负责关闭；没有控制权时为`None`。
            owner: Owner子进程，用于发现它已经退出并回收它；没有时为`None`。
        """
        self._store = store
        self._lease = lease
        self._run_directory = run_directory
        self._owner_identity = owner_identity
        self._control_fd = control_fd
        self._owner = owner
        self._lock = asyncio.Lock()
        # 已投影进Lease的最大回执序号（Owner自己的序号，不是Lease的CAS序号）；0表示还没有投影过。
        # 只有序号更大的回执才会再投影，同一份回执反复读到时不产生迁移。
        self._last_receipt_sequence = 0
        # `aclose`已调用过；之后再调用`aclose`直接返回。
        self._closed = False

    @property
    def lease(self) -> ProcessLease:
        """最近一次迁移后的Lease快照；读取它不访问磁盘，也不刷新回执。"""
        return self._lease

    async def refresh(self) -> ProcessLease:
        """验证签名Owner回执并以CAS推进Lease；Owner已退出而回执缺失或不是终态时保守标记UNKNOWN。

        流程（全程持有`_lock`）：
        1. Lease已是终态时原样返回，不读回执；
        2. 先记下Owner子进程是否已经退出（只有本句柄持有Owner子进程时才能判断）；
        3. 在线程里读取并认证`receipt.json`（HMAC、Process ID、Owner身份）。回执不存在时：
           Owner已退出则记为`unknown/cleanup_failed`，否则Lease不变；其他认证错误原样抛出；
        4. 回执序号大于已投影的序号时，把回执投影成一次Lease迁移并提交；
        5. 第2步已确认Owner退出、而Lease仍不是终态时，记为`unknown/host_lost`。

        取消：在第3步等待读线程时被取消，读线程照常跑完，但结果被丢弃、Lease不变；锁随
        `async with`释放。第4、5步不含`await`，不会被取消打断到一半。

        Returns:
            本次刷新后的Lease快照；没有新回执时就是原快照。

        Raises:
            KernelError: 回执认证失败（`process_owner_receipt_invalid`、
                `process_owner_token_invalid`，见`read_owner_receipt`）；Lease迁移被存储拒绝
                （`process_lease_stale`、`process_transition_invalid`）；投影出的Lease不合法
                （`process_lease_invalid`）。
        """
        async with self._lock:
            if self._lease.state in _TERMINAL_STATES:
                return self._lease
            owner_gone = self._owner_exited()  # 先于读回执：退出前写下的最后一份回执一定读得到
            try:
                receipt = await asyncio.to_thread(
                    read_owner_receipt,
                    self._run_directory / "receipt.json",
                    owner_token=self._lease.owner_token,
                    process_id=self._lease.process_id,
                    owner_identity=self._owner_identity,
                )
            except KernelError as error:
                if error.code != "process_owner_receipt_missing":
                    raise
                return self._mark_unknown("cleanup_failed") if owner_gone else self._lease
            self._owner_identity = self._owner_identity or receipt.owner_identity
            if receipt.sequence > self._last_receipt_sequence:
                self._last_receipt_sequence = receipt.sequence
                self._apply_receipt(receipt)
            if owner_gone and self._lease.state not in _TERMINAL_STATES:
                return self._mark_unknown("host_lost")
            return self._lease

    async def wait(self, cancel: CancelToken | None = None) -> ProcessLease:
        """轮询回执直到Lease进入终态，回收Owner子进程后返回终态Lease。

        取消不会让本调用提前返回：`cancel`置位时向Owner发一次`cancelled`停止命令，然后继续等到
        终态，结果体现在Lease的`stop_reason`里而不是异常。调用方任务被取消时同样先请求停止并等到
        终态，再抛出`CancelledError`。

        流程：
        1. 每轮先看`cancel`：第一次发现它已置位时调用`stop("cancelled")`，之后不再重复发送；
        2. `refresh`读取回执推进Lease；
        3. 仍未到终态时按`receipt_poll_delays(0.02)`等待（1、2、4、8、16毫秒，之后固定20毫秒），
           回到第1步；
        4. 到终态后在线程里`wait`回收Owner子进程，再返回Lease。

        调用方任务在第1～3步任一`await`处被取消时：先`stop("cancelled")`（不受保护，任务再次
        被取消会打断它），再在`asyncio.shield`里以固定20毫秒间隔轮询到终态——shield保证即使
        外层再次被取消，轮询任务也继续跑到Lease落入终态，不会把Lease留在`stopping`；最后重新抛出
        `CancelledError`。这条路径不执行第4步：Owner子进程不在这里等待回收；只有此前`refresh`
        里的`poll`已发现它退出时，它才已被回收。

        Args:
            cancel: 当前Turn的取消令牌；为`None`时只能靠任务取消、进程自行结束或Owner按截止时间
                终止进程。

        Returns:
            终态Lease（`exited`、`failed`或`unknown`）；进程的退出码、停止原因与输出摘要都在其中。

        Raises:
            KernelError: 回执无法通过验证（`process_owner_receipt_invalid`等），或Lease迁移被
                存储拒绝（`process_lease_stale`、`process_transition_invalid`等）。
            asyncio.CancelledError: 调用方任务被取消，且停止请求已发出。
        """
        # `cancellation_sent`：本次等待是否已因`cancel`发过停止命令；
        # `delays`：轮询间隔序列，单位秒。
        cancellation_sent, delays = False, receipt_poll_delays(0.02)
        try:
            while self._lease.state not in _TERMINAL_STATES:
                if cancel is not None and cancel.cancelled and not cancellation_sent:
                    cancellation_sent = True
                    await self.stop("cancelled")
                await self.refresh()
                if self._lease.state not in _TERMINAL_STATES:
                    await asyncio.sleep(next(delays))
        except asyncio.CancelledError:
            # 任务被取消：请求停止，并在shield里等到终态，保证Lease不停在非终态。
            await self.stop("cancelled")
            await asyncio.shield(self._wait_terminal())
            raise
        await self._reap_owner()
        return self._lease

    async def send_stdin(self, data: bytes) -> None:
        """把一段数据经Owner写入目标进程的stdin。

        返回只表示命令已写入控制管道，不表示目标进程已经读到。累计输入超过Spec的输入预算或stdin
        已关闭时，Owner以`input_limit`终止进程。

        Args:
            data: 要写入的原始字节，类型必须恰好是`bytes`，长度 1 到 65536 字节（64 KiB）；
                在控制帧里以Base64编码传输。

        Raises:
            KernelError: `process_input_invalid`（长度或类型不符）、`process_not_owned`（已到终态
                或本句柄没有控制管道）、`process_control_lost`（控制管道已断开）。
        """
        if type(data) is not bytes or not data or len(data) > 64 * 1024:
            raise KernelError("process_input_invalid", "Process stdin分片无效")
        await self._send(
            ProcessOwnerCommand(
                operation="stdin", data_base64=base64.b64encode(data).decode("ascii")
            )
        )

    async def close_stdin(self) -> None:
        """请求Owner关闭目标进程的stdin；已排队的输入先写完。

        Raises:
            KernelError: `process_not_owned`或`process_control_lost`，含义同`send_stdin`。
        """
        await self._send(ProcessOwnerCommand(operation="close_stdin"))

    async def resize(self, columns: int, rows: int) -> None:
        """请求Owner调整PTY尺寸。只对PTY终端有效：pipe终端的Owner收到后按故障终止进程。

        Args:
            columns: 终端列数，单位是字符格，取值 20 到 1000。
            rows: 终端行数，单位是字符行，取值 5 到 1000。

        Raises:
            KernelError: `process_terminal_invalid`（列数不在20到1000或行数不在5到1000之间）、
                `process_not_owned`、`process_control_lost`。
        """
        try:
            command = ProcessOwnerCommand(operation="resize", columns=columns, rows=rows)
        except ValidationError:
            raise KernelError("process_terminal_invalid", "Process终端尺寸无效") from None
        await self._send(command)

    async def stop(self, reason: Literal["cancelled", "closed"] = "cancelled") -> None:
        """请求Owner终止整个进程树；只发出请求，不等进程结束（等待用`wait`）。

        Lease为running时先迁移为stopping再发命令。已到终态时什么都不做；控制管道已经断开时不报
        错，结局仍由回执决定。Owner只记录最先到达的停止原因，所以本次的`reason`不一定是最终原因。

        流程（全程持有`_lock`，与`refresh`互斥）：
        1. Lease已是终态时直接返回；
        2. Lease是`running`时先提交`running`→`stopping`迁移（`starting`与`stopping`不迁移）；
        3. 写入`stop`控制帧；管道已断开（`process_control_lost`）时吞掉错误返回。

        取消：第3步在线程里写控制帧，等待期间被取消时写线程照常完成，第2步的迁移已经提交。

        Args:
            reason: 停止原因，`cancelled`表示调用方取消，`closed`表示句柄或Supervisor关闭。

        Raises:
            KernelError: `process_not_owned`，本句柄没有控制管道（注意此时第2步的迁移已经提交）；
                以及Lease迁移被存储拒绝时的错误（`process_lease_stale`等）。
        """
        async with self._lock:
            if self._lease.state in _TERMINAL_STATES:
                return
            if self._lease.state == "running":
                updated = _validated_lease(
                    self._lease,
                    state="stopping",
                    sequence=self._lease.sequence + 1,
                )
                self._store.transition(self._lease, updated)
                self._lease = updated
            try:
                await self._send_locked(ProcessOwnerCommand(operation="stop", reason=reason))
            except KernelError as error:
                if error.code != "process_control_lost":
                    raise

    async def output(self, stream: Literal["stdout", "stderr"]) -> bytes:
        """刷新Lease后读取一路已落盘的输出前缀，并按Lease里的字节数与SHA-256核对。

        流程：
        1. `refresh`一次，让Lease里的输出摘要跟上最近一份回执；
        2. 以只读、不跟随符号链接（平台支持`O_NOFOLLOW`时）的方式打开`<stream>.bin`，最多读
           Lease记录的`persisted_bytes`字节；文件之后追加的字节不读；
        3. 读到的字节数与SHA-256必须都等于Lease里的记录。

        Args:
            stream: 要读取的输出流，`stdout`或`stderr`。

        Returns:
            脱敏后的落盘内容；输出超过预算时只是前缀。进程仍在运行时是截至最近一份回执的部分。

        Raises:
            KernelError: `process_output_corrupt`，文件不可读或与Lease不一致；以及`refresh`
                可能抛出的错误。
        """
        await self.refresh()
        observation = self._lease.stdout if stream == "stdout" else self._lease.stderr
        path = self._run_directory / f"{stream}.bin"
        try:
            # 拒绝把输出文件替换成符号链接后读到Run目录以外的内容。
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(path, flags)
            try:
                body = bytearray()
                while len(body) < observation.persisted_bytes:
                    chunk = os.read(descriptor, observation.persisted_bytes - len(body))
                    if not chunk:
                        break
                    body.extend(chunk)
            finally:
                os.close(descriptor)
        except OSError:
            raise KernelError("process_output_corrupt", "Process输出Artifact不可读取") from None
        result = bytes(body)
        if (
            len(result) != observation.persisted_bytes
            or hashlib.sha256(result).hexdigest() != observation.persisted_sha256
        ):
            raise KernelError("process_output_corrupt", "Process输出Artifact与Lease不一致")
        return result

    async def _terminal_owner_receipt(self) -> OwnerReceipt:
        """持有原句柄锁，重验终态的原回执而非相信退出缓存。

        确认磁盘上的回执仍是当初投影进`exited` Lease的那一份。当前产品代码没有调用它；测试用它取回
        认证过的终态回执，核对Owner写入的原始字节观察（`raw_stdout`/`raw_stderr`）。

        Returns:
            重新读取并认证过的终态回执，其状态、Owner身份、PID、时间、退出码、停止原因与两路输出
            摘要都等于当前Lease，序号等于最后一次投影的序号。

        Raises:
            KernelError: `process_owner_receipt_invalid`，Lease不是`exited`或回执与Lease不一致；
                以及`read_owner_receipt`的认证错误。
        """
        async with self._lock:
            return await read_terminal_owner_receipt(
                self._lease, self._run_directory, accepted_sequence=self._last_receipt_sequence
            )

    async def aclose(self) -> None:
        """释放句柄：进程还没到终态时以`closed`原因停止并等到终态，然后关闭控制管道。可重复调用。

        `_closed`在第一次调用时立即置位，所以等待期间被取消后再次调用不会重新停止；被取消时的
        行为同`wait`（在shield里等到终态再抛出`CancelledError`），控制管道此时由进入终态的迁移
        关闭。

        Raises:
            KernelError: `stop`与`wait`传出的错误。
        """
        if self._closed:
            return
        self._closed = True
        if self._lease.state not in _TERMINAL_STATES:
            await self.stop("closed")
            await self.wait()
        self._close_control()

    async def _send(self, command: ProcessOwnerCommand) -> None:
        """获取`_lock`后写入一条控制帧；规则同`_send_locked`。

        Args:
            command: 已通过合同校验的控制帧。

        Raises:
            KernelError: 同`_send_locked`。
        """
        async with self._lock:
            await self._send_locked(command)

    async def _send_locked(self, command: ProcessOwnerCommand) -> None:
        """在已持有`_lock`时把一条控制帧完整写入管道；写失败即关闭管道并报控制通道断开。

        控制帧是一行UTF-8 JSON，以换行结尾。写入在线程里进行，因为管道满时`os.write`会阻塞；
        等待期间被取消时写线程照常完成，帧仍完整写入。

        Args:
            command: 已通过合同校验的控制帧。

        Raises:
            KernelError: `process_not_owned`，Lease已是终态或本句柄没有控制管道；
                `process_control_lost`，写入失败（Owner已退出、管道断开），此时管道已被关闭。
        """
        if self._lease.state in _TERMINAL_STATES or self._control_fd is None:
            raise KernelError("process_not_owned", "当前Runtime不拥有该Process控制通道")
        body = command.model_dump_json(warnings="error").encode("utf-8") + b"\n"
        try:
            await asyncio.to_thread(self._write_all, self._control_fd, body)
        except OSError:
            self._close_control()
            raise KernelError("process_control_lost", "Process owner控制通道已经断开") from None

    @staticmethod
    def _write_all(descriptor: int, body: bytes) -> None:
        """把`body`全部写入阻塞描述符，处理短写；在线程里调用。

        Supervisor也把它交给`deliver_owner_start`写Start帧。

        Args:
            descriptor: 控制管道写端。
            body: 一个完整的控制帧或Start帧，以换行结尾。

        Raises:
            OSError: `os.write`失败（例如管道读端已关闭时的`BrokenPipeError`），或某次写入返回
                0 字节（报`short control write`）。
        """
        view = memoryview(body)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short control write")
            view = view[written:]

    def _apply_receipt(self, receipt: OwnerReceipt) -> ProcessLease:
        """把一份已验证的回执投影成Lease迁移并提交；进入终态后关闭控制管道。

        调用方持有`_lock`。投影规则见`lease_changes_from_receipt`：Lease序号加 1，回执自己的序号
        不进入Lease。

        Args:
            receipt: 已通过HMAC与身份认证、序号大于已投影序号的回执。

        Returns:
            提交后的新Lease，同时成为本句柄的当前快照。

        Raises:
            KernelError: `process_lease_invalid`，投影结果不合法；`process_transition_invalid`、
                `process_lease_stale`，存储拒绝迁移。失败时本句柄的快照不变。
        """
        current = self._lease
        updated = _validated_lease(current, **lease_changes_from_receipt(current, receipt))
        self._store.transition(current, updated)
        self._lease = updated
        if updated.state in _TERMINAL_STATES:
            self._close_control()
        return updated

    def _mark_unknown(self, reason: Literal["host_lost", "cleanup_failed"]) -> ProcessLease:
        """没有回执可依据时把Lease记为`unknown`终态：不断言进程已经停止，也不断言它还在。

        提交迁移后关闭控制管道。`reconcile`在等不到回执时也经它收尾。

        Args:
            reason: 写入Lease的停止原因：`host_lost`表示Owner已退出而回执不是终态，或恢复时等不到
                终态回执；`cleanup_failed`表示Owner已退出且从未发布回执。

        Returns:
            提交后的`unknown`终态Lease，`finished_at`是当前UTC时间。

        Raises:
            KernelError: `process_lease_invalid`、`process_transition_invalid`、
                `process_lease_stale`，存储拒绝迁移。
        """
        current = self._lease
        updated = _validated_lease(
            current,
            state="unknown",
            sequence=current.sequence + 1,
            finished_at=datetime.now(UTC),
            stop_reason=reason,
        )
        self._store.transition(current, updated)
        self._lease = updated
        self._close_control()
        return updated

    def _owner_exited(self) -> bool:
        """以非阻塞的`poll`检查Owner子进程是否已经退出；已退出时`poll`同时回收它。

        Returns:
            本句柄持有Owner子进程且它已退出时为真；没有Owner子进程（恢复或只读句柄）或它仍在
            运行时为假。
        """
        return self._owner is not None and self._owner.poll() is not None

    async def _wait_terminal(self) -> None:
        """以固定20毫秒间隔轮询到终态；供任务被取消后的收尾使用。

        `wait`把它包在`asyncio.shield`里运行，外层再次被取消时它仍继续轮询。

        Raises:
            KernelError: `refresh`传出的回执认证或Lease迁移错误；此时轮询结束，Lease停在最后一次
                成功迁移的状态。
        """
        while self._lease.state not in _TERMINAL_STATES:
            await self.refresh()
            await asyncio.sleep(0.02)

    async def _reap_owner(self) -> None:
        """在线程里等待Owner子进程退出并回收它，之后本句柄不再持有它；没有Owner子进程时什么都不做。

        只在Lease已到终态后调用：Owner发布终态回执后很快退出，这里的等待通常很短。
        """
        if self._owner is not None:
            await asyncio.to_thread(self._owner.wait)
            self._owner = None

    def _close_control(self) -> None:
        """关闭控制管道写端（忽略关闭错误），之后本句柄不再能下发控制帧；可重复调用。

        Owner读到控制管道EOF时，若进程还没结束，会以`host_lost`终止进程树。
        """
        if self._control_fd is not None:
            try:
                os.close(self._control_fd)
            except OSError:
                pass
            self._control_fd = None


class _ProcessObservation:
    """提供不改变Owner状态的Lease与输出查询。

    POSIX与Windows Supervisor的共同基类，字段由子类的构造函数赋值。
    """

    # 状态根下的Lease库`process-leases.db`，由Supervisor创建并在`aclose`时关闭。
    _store: SQLiteProcessLeaseStore
    # 本Supervisor实例启动的进程句柄，按Process ID索引；`aclose`时逐个关闭后清空。
    _handles: dict[UUID, SupervisedProcess]
    # 各次运行目录的父目录`<state_root>/runs`；每次运行的目录是`runs/<process_id>/`。
    _runs: Path
    # 只有显式开启的POSIX Supervisor保有待命Owner（ADR 0168 D6）；其余每条命令现场启动Owner。
    _standby: OwnerStandby | None = None

    def status(self, process_id: UUID) -> ProcessLease:
        """只读返回持久Lease；不会刷新Owner、发送信号或改变状态。

        Args:
            process_id: 要查询的进程的Process ID。

        Returns:
            Lease库里该进程的当前Lease。

        Raises:
            KernelError: `process_lease_not_found`，库里没有该进程；`process_store_corrupt`，
                记录损坏。
        """

        return self._store.load(process_id)

    def active_leases(self) -> tuple[ProcessLease, ...]:
        """只读返回Lease库里全部未到终态的Lease，按Process ID排序。

        结果包含以前的宿主进程留下的Lease；启动恢复据此找出需要`reconcile`的进程。

        Returns:
            状态为`prepared`、`starting`、`running`或`stopping`的全部Lease；没有时是空元组。

        Raises:
            KernelError: `process_store_corrupt`，库里的记录损坏。
        """
        return self._store.active()

    async def output(self, process_id: UUID, stream: Literal["stdout", "stderr"]) -> bytes:
        """按Lease摘要读取持久前缀；重启后也不要求原控制句柄仍存在。

        本Supervisor启动过该进程时复用原句柄（`refresh`可能因此推进Lease）；否则从库里读出Lease，
        建一个没有控制权的临时句柄来读取。

        Args:
            process_id: 要读取输出的进程的Process ID。
            stream: `stdout`或`stderr`。

        Returns:
            同`SupervisedProcess.output`：经Lease里的字节数与SHA-256核对过的脱敏输出前缀。

        Raises:
            KernelError: `process_lease_not_found`；`process_output_corrupt`；以及`refresh`
                传出的错误。
        """

        handle = self._handles.get(process_id)
        if handle is None:
            lease = self._store.load(process_id)
            handle = SupervisedProcess(
                self._store,
                lease,
                self._runs / str(process_id),
                lease.owner_identity,
            )
        return await handle.output(stream)


class PosixProcessSupervisor(_ProcessObservation):
    """POSIX上的Process Supervisor：在一个状态根目录下启动、查询、恢复受监督进程。

    状态根里是Lease库`process-leases.db`和各次运行的目录`runs/<process_id>/`（回执与落盘输出）。
    实例拥有Lease库连接、它启动的全部句柄和可选的待命Owner；`aclose`以`closed`原因停止仍在运行的
    进程并释放这些资源，用作异步上下文管理器时退出即关闭。

    Owner能力在构造时探测并冻结，每次启动前重新探测：Owner实现或解释器发生变化后拒绝启动。
    实例绑定一个事件循环。
    """

    def __init__(
        self,
        state_root: str | Path,
        *,
        terminate_grace_seconds: float = 0.5,
        output_redaction: OutputRedactionSource | None = None,
        standby_owner: bool = False,
    ) -> None:
        """standby_owner为真时为下一条命令预先启动Owner（ADR 0168 D6），供连续执行命令的宿主用。

        流程：核对平台与终止宽限 → 准备私有状态根与`runs`目录 → 打开Lease库 → 探测并冻结Owner
        能力。任一步失败都抛错，已打开的Lease库不会被关闭（构造失败的实例不可用）。

        Args:
            state_root: 状态根目录；不存在时创建，必须是当前用户私有的真实目录。
            terminate_grace_seconds: Owner发出SIGTERM后等多少秒补发SIGKILL，取值 0 到 5 秒；
                同时决定`reconcile`等待终态回执的时长。
            output_redaction: 除注入的Secret之外，输出落盘前还要脱敏的原值来源；为`None`时只脱敏
                注入的Secret。
            standby_owner: 是否保有待命Owner。第一条命令仍然现场启动Owner，之后每次交付Start帧
                后都在后台为下一条命令准备一个。

        Raises:
            KernelError: `process_platform_unsupported`、`process_invalid_limits`、
                `process_state_invalid`（状态根不安全）、`process_store_version`、
                `process_capability_unavailable`（Owner实现无法取证）。
        """
        if os.name != "posix":
            raise KernelError("process_platform_unsupported", "POSIX Process Supervisor不可用")
        if not 0 <= terminate_grace_seconds <= 5:
            raise KernelError("process_invalid_limits", "Process终止宽限无效")
        # 状态根：Lease库与`runs/`的父目录，权限收为当前用户私有。
        self._root = _safe_state_root(state_root)
        self._runs = _safe_state_root(self._root / "runs")
        self._store = SQLiteProcessLeaseStore(self._root / "process-leases.db")
        # 写入每个Start帧的终止宽限，单位秒。
        self._terminate_grace = terminate_grace_seconds
        self._output_redaction = output_redaction
        # 交给`materialize_owner_environment`的平台名，决定环境变量名的比较规则。
        self._platform: Literal["posix", "windows"] = "posix"
        # 构造时冻结的Owner能力；每次启动前与重新探测的结果比较。
        self._capability = probe_posix_process_capability()
        self._handles: dict[UUID, SupervisedProcess] = {}
        if standby_owner:
            # 待命Owner的实现摘要在后台线程里重新探测，交接时与冻结能力的摘要比较。
            self._standby = OwnerStandby(
                lambda: spawn_standby_owner(self._root, self._runs),
                lambda: self._probe_capability().digest,
            )
        # `aclose`已调用过；之后`start`以`process_closed`拒绝。
        self._closed = False

    @property
    def capability(self) -> ProcessCapabilityProbe:
        """构造时冻结的Owner能力；构建计划和调用`start`必须使用这一份。"""
        return self._capability

    async def __aenter__(self) -> Self:
        """返回Supervisor本身；构造函数已完成全部准备。"""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """退出上下文时调用`aclose`；不吞掉上下文里的异常。"""
        await self.aclose()

    async def start(
        self,
        plan: ExecutionPlanV2,
        spec: ProcessSpec,
        capability: ProcessCapabilityProbe,
        *,
        workspace: str | Path,
        environment: Mapping[str, str],
        secrets: ResolvedSecretEnvironment | None = None,
        checkpoint: ExecutionApprovalCheckpoint | None = None,
        intent_arguments: Mapping[str, JsonValue] | None = None,
    ) -> SupervisedProcess:
        """绑定Execution Plan后启动独立Owner；已有Process ID或失效审批均拒绝执行。

        返回时Owner已经报告了启动结果：Lease通常是running，目标进程没能启动时是failed，极快结束的
        命令可能已经是exited。之后用返回的句柄`wait`或控制进程。

        Lease写入之前的失败不留下任何持久状态。写入之后Lease就是这次启动的唯一事实：Owner启动或
        交付失败时它被记为failed；等待Owner期间调用方任务被取消时它停在starting，交给`reconcile`
        收尾。

        Args:
            plan: 已定稿的执行计划；它的Workspace快照、环境和Secret绑定都会在这里重新核对。
            spec: 要运行的进程；其`process_id`同时是Lease与Run目录的标识。
            capability: 构建计划时使用的Owner能力，必须等于`self.capability`。
            workspace: Workspace根目录；进程的工作目录是它下面计划指定的相对路径。
            environment: 目标进程的环境变量（不含Secret），必须与计划绑定的完全一致。
            secrets: 已解析的Secret；其绑定必须与计划一致，名称不得与`environment`重复。
            checkpoint: 计划的审批检查点；策略为需要审批时必须提供。
            intent_arguments: 计划里记录的公开参数；省略时要求计划的参数就是Spec本身。

        Returns:
            持有控制管道的进程句柄，同时登记在本Supervisor上，随`aclose`一起关闭。

        Raises:
            KernelError: 写入Lease之前——`process_closed`、`approval_required`、
                `process_capability_mismatch`、`process_already_exists`或`process_lease_conflict`
                （该Process ID已有Lease）、`execution_plan_stale`（Workspace或环境已变化）、
                `secret_binding_mismatch`、`process_spec_invalid`、
                `process_output_protection_unavailable`等。写入Lease之后——`process_launch_failed`
                （Run目录无法创建、Owner启动失败，或Owner在500次轮询、约5秒内没有报告结果）。
        """
        binding = _host_binding(plan, spec, capability, environment, intent_arguments)
        return await self._start_bound(
            plan,
            spec,
            capability,
            binding,
            workspace=workspace,
            environment=environment,
            secrets=secrets,
            checkpoint=checkpoint,
        )

    async def start_prepared(
        self,
        plan: ExecutionPlanV2,
        spec: ProcessSpec,
        capability: ProcessCapabilityProbe,
        binding: ProcessLaunchBinding,
        *,
        workspace: str | Path,
        environment: Mapping[str, str],
        secrets: ResolvedSecretEnvironment | None = None,
        checkpoint: ExecutionApprovalCheckpoint | None = None,
        external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None = None,
    ) -> SupervisedProcess:
        """按调用方已经构建好的Container启动绑定启动Owner。

        与`start`的区别：启动绑定不在这里从计划推导，而由容器运行时给出（Spec的命令行是它物化出的
        容器启动命令）；并且可以给出Workspace之外的资源根，供快照核对使用。其余语义、返回值与错误
        同`start`。

        Args:
            plan: 同`start`。
            spec: 同`start`；命令行是容器运行时物化出的容器客户端命令。
            capability: 同`start`。
            binding: `kind`为container的启动绑定，由容器运行时按计划与Spec构建。
            workspace: 同`start`。
            environment: 同`start`。
            secrets: 同`start`。
            checkpoint: 同`start`。
            external_roots: 外部资源根的名称到（路径、访问方式）的映射，交给
                `verify_workspace_snapshot`核对计划里记录的外部资源快照；为`None`时没有外部资源根。

        Returns:
            同`start`。

        Raises:
            KernelError: `process_binding_invalid`，绑定不是Container绑定；其余同`start`。
        """
        if binding.kind != "container":
            raise KernelError("process_binding_invalid", "预物化Process必须来自Container绑定")
        return await self._start_bound(
            plan,
            spec,
            capability,
            binding,
            workspace=workspace,
            environment=environment,
            secrets=secrets,
            checkpoint=checkpoint,
            external_roots=external_roots,
        )

    async def _start_bound(
        self,
        plan: ExecutionPlanV2,
        spec: ProcessSpec,
        capability: ProcessCapabilityProbe,
        binding: ProcessLaunchBinding,
        *,
        workspace: str | Path,
        environment: Mapping[str, str],
        secrets: ResolvedSecretEnvironment | None,
        checkpoint: ExecutionApprovalCheckpoint | None,
        external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None = None,
    ) -> SupervisedProcess:
        """`start`与`start_prepared`共用的启动流程。

        顺序不能调换：全部核对（审批、能力、重复启动、Workspace快照、环境与Secret）和Start帧的
        构造都在写入Lease之前完成，所以这些失败不留痕迹；Lease先于Run目录和Owner落盘，所以任何
        已经启动的Owner都有Lease可查。

        流程：
        1. Supervisor未关闭、计划已获有效批准、Owner能力等于冻结能力且重新探测仍相同；
        2. 该Process ID没有Lease：有同一计划的Lease报`process_already_exists`，有别的计划的
           报`process_lease_conflict`（同一Process ID只启动一次，不自动重放）；
        3. 核对Workspace快照，物化Owner环境（核对环境与Secret绑定）；
        4. 准备`prepared` Lease，生成本次的Owner身份（32 字节随机数的十六进制），构造Start帧并
           加上输出保护；
        5. 写入`prepared` Lease（序号0）；
        6. 创建Run目录；失败时Lease记为`failed/launch_failed`（序号1），报`process_launch_failed`；
        7. Lease迁移为`starting`（序号1）；
        8. 把Start帧交给待命Owner或现场启动的Owner；普通异常时Lease记为`failed/launch_failed`
           （序号2），报`process_launch_failed`；
        9. 开启待命Owner时为下一条命令准备一个；建立句柄并登记；
        10. 按`receipt_poll_delays(0.01, limit=500)`轮询回执（1、2、4、8毫秒，之后每次10毫秒，
            共500次、约4.975秒），Lease离开`starting`即返回句柄；
        11. 轮询耗尽时以`closed`停止进程、等到终态，再报`process_launch_failed`。

        取消：第1～4步没有持久副作用。第8步等待时被取消（`CancelledError`不是`Exception`），
        后台的启动或写入可能仍在进行，所以Lease停在`starting`，由`reconcile`收尾。第10步被取消时
        句柄已登记，进程继续运行，Supervisor的`aclose`会以`closed`停止它。

        Args:
            plan: 同`start`。
            spec: 同`start`。
            capability: 同`start`。
            binding: 已构建的启动绑定（宿主或容器），其摘要写入Lease。
            workspace: 同`start`。
            environment: 同`start`。
            secrets: 同`start`。
            checkpoint: 同`start`。
            external_roots: 同`start_prepared`；`start`路径上为`None`。

        Returns:
            同`start`。

        Raises:
            KernelError: 同`start`。
        """
        # 1. 关闭、审批与能力核对。
        if self._closed:
            raise KernelError("process_closed", "Process Supervisor已经关闭")
        if not execution_is_approved(plan, checkpoint):
            raise KernelError("approval_required", "Execution Plan尚未获得有效批准")
        if capability != self._capability or self._probe_capability() != self._capability:
            raise KernelError("process_capability_mismatch", "Process owner能力与平台不一致")
        # 2. 同一Process ID只启动一次：已有Lease即拒绝，区分同一计划的重复启动与ID冲突。
        try:
            existing = self._store.load(spec.process_id)
        except KernelError as error:
            if error.code != "process_lease_not_found":
                raise
        else:
            if (
                existing.plan_id != plan.plan_id
                or existing.plan_fingerprint != plan.fingerprint
                or existing.process_spec_digest != spec.digest
                or existing.capability_digest != capability.digest
                or existing.launch_binding_digest != binding.digest
            ):
                raise KernelError("process_lease_conflict", "Process ID已绑定其他执行计划")
            raise KernelError("process_already_exists", "Process已经创建；禁止自动重放")
        # 3. Workspace快照与环境、Secret绑定核对；`checked_environment`含Secret值，只进Start帧。
        verify_workspace_snapshot(plan.workspace, workspace, external_roots=external_roots)
        checked_environment, secret_names = materialize_owner_environment(
            plan, binding, environment, secrets, self._platform
        )
        # 4. 准备Lease与Start帧；`owner_identity`是本次Owner实例的随机标识，回执必须带同一个值。
        lease = prepare_process_lease(plan, spec, capability, binding=binding)
        owner_identity = os.urandom(32).hex()
        try:
            request = ProcessOwnerStart(
                process_id=spec.process_id,
                owner_identity=owner_identity,
                owner_token=lease.owner_token,
                argv=self._materialize_argv(spec),
                cwd=str(
                    Path(workspace) / ("" if plan.workspace.cwd == "." else plan.workspace.cwd)
                ),
                environment=checked_environment,
                secret_names=secret_names,
                terminal=spec.terminal,
                stdin=spec.stdin,
                deadline=lease.deadline,
                output_bytes=spec.output_bytes,
                input_bytes=spec.input_bytes,
                columns=spec.columns,
                rows=spec.rows,
                terminate_grace_seconds=self._terminate_grace,
            )
        except (ValidationError, ValueError, TypeError):
            raise KernelError("process_spec_invalid", "Process owner启动请求无效") from None
        owner_request = protected_owner_start(request, self._output_redaction)
        # 5. 从这里起Lease是本次启动的唯一事实，之后的失败都要落到Lease上。
        self._store.create(lease)
        run_directory = self._runs / str(spec.process_id)
        # 6. Run目录必须是新建的私有目录，不复用已有目录。
        try:
            _create_run_directory(run_directory)
        except (OSError, KernelError):
            failed = _validated_lease(
                lease,
                state="failed",
                sequence=1,
                finished_at=datetime.now(UTC),
                stop_reason="launch_failed",
            )
            self._store.transition(lease, failed)
            raise KernelError("process_launch_failed", "Process owner状态目录创建失败") from None
        # 7～8. 进入starting后交付Start帧；Owner读到完整的Start帧之后才创建目标进程。
        starting = _validated_lease(lease, state="starting", sequence=1)
        self._store.transition(lease, starting)
        try:
            launch = await deliver_owner_start(
                self._standby,
                self._capability.digest,
                lambda read_fd: self._spawn_owner(read_fd, run_directory),
                SupervisedProcess._write_all,
                owner_request.model_dump_json(warnings="error").encode("utf-8") + b"\n",
            )
        except Exception:
            # 普通启动异常已完成；等待取消不证明后台 spawn 结束，不能落 failed。
            failed = _validated_lease(
                starting,
                state="failed",
                sequence=2,
                finished_at=datetime.now(UTC),
                stop_reason="launch_failed",
            )
            self._store.transition(starting, failed)
            raise KernelError("process_launch_failed", "Process owner启动失败") from None
        # 9. 准备下一条命令的待命Owner，登记句柄。
        if self._standby is not None:
            self._standby.prepare()  # 为下一条命令预先启动Owner；本条命令不等它
        handle = SupervisedProcess(
            self._store,
            starting,
            run_directory,
            owner_identity,
            control_fd=launch.control_fd,
            owner=launch.owner,
        )
        self._handles[spec.process_id] = handle
        # 10～11. 等Owner报告启动结果；超出轮询次数时停止进程，按启动失败报告。
        for delay_seconds in receipt_poll_delays(0.01, limit=500):
            await handle.refresh()
            if handle.lease.state != "starting":
                return handle
            await asyncio.sleep(delay_seconds)
        await handle.stop("closed")
        await handle.wait()
        raise KernelError("process_launch_failed", "Process owner未在时限内报告启动结果")

    def _probe_capability(self) -> ProcessCapabilityProbe:
        """重新探测本平台的Owner能力；Windows子类覆盖。

        Returns:
            当前的POSIX Owner能力，其实现摘要覆盖Owner源码与解释器文件身份。

        Raises:
            KernelError: `process_capability_unavailable`，Owner实现无法取证。
        """
        return probe_posix_process_capability()

    def _materialize_argv(self, spec: ProcessSpec) -> tuple[str, ...]:
        """把Spec变成本平台实际执行的命令行；Windows子类覆盖。

        Args:
            spec: 要运行的进程。

        Returns:
            交给Owner的`argv`，规则见模块函数`_materialize_argv`。

        Raises:
            KernelError: `process_capability_mismatch`，调用方式不是`argv`或`posix_sh`。
        """
        return _materialize_argv(spec)

    def _spawn_owner(self, read_fd: int, run_directory: Path) -> subprocess.Popen[bytes]:
        """现场启动一个Owner子进程并把控制管道读端交给它；Windows子类覆盖。

        Args:
            read_fd: 控制管道读端，Owner继承它；调用方在启动后关闭自己手里的这一份。
            run_directory: 本次运行的Run目录，以`--run-directory`传给Owner。

        Returns:
            新启动的Owner子进程，在新会话里运行（见`spawn_posix_owner`）。

        Raises:
            OSError: 解释器无法启动。
        """
        return spawn_posix_owner(self._root, read_fd, "--run-directory", str(run_directory))

    async def run(
        self,
        plan: ExecutionPlanV2,
        spec: ProcessSpec,
        capability: ProcessCapabilityProbe,
        *,
        workspace: str | Path,
        environment: Mapping[str, str],
        secrets: ResolvedSecretEnvironment | None = None,
        checkpoint: ExecutionApprovalCheckpoint | None = None,
        intent_arguments: Mapping[str, JsonValue] | None = None,
        cancel: CancelToken | None = None,
    ) -> ProcessLease:
        """启动进程并等它结束，返回终态Lease；等同于`start`之后对句柄调用`wait(cancel)`。

        进程自身的结局（非零退出、超时、取消、超出预算）不抛异常，都体现在返回的Lease里。参数与
        启动阶段的错误见`start`，等待阶段的取消语义与错误见`SupervisedProcess.wait`。

        Args:
            plan: 同`start`。
            spec: 同`start`。
            capability: 同`start`。
            workspace: 同`start`。
            environment: 同`start`。
            secrets: 同`start`。
            checkpoint: 同`start`。
            intent_arguments: 同`start`。
            cancel: 交给`wait`的取消令牌；为`None`时只能靠任务取消或进程自行结束。

        Returns:
            终态Lease（`exited`、`failed`或`unknown`）。

        Raises:
            KernelError: `start`与`SupervisedProcess.wait`传出的错误。
        """
        handle = await self.start(
            plan,
            spec,
            capability,
            workspace=workspace,
            environment=environment,
            secrets=secrets,
            checkpoint=checkpoint,
            intent_arguments=intent_arguments,
        )
        return await handle.wait(cancel)

    async def reconcile(self, process_id: UUID) -> ProcessLease:
        """为一个可能由以前的宿主进程留下的Lease确定结局，返回终态Lease。

        只读取回执和推进Lease，不发信号、不重新启动：
        - 已是终态的Lease原样返回；
        - prepared说明Owner从未启动，记为failed；
        - 其余状态在一段有限时间内（至少1秒，随终止宽限期延长）等待Owner的终态回执；等不到则记
          为`unknown`，原因`host_lost`。

        等待的轮数是`max(50, int((终止宽限秒数 + 1) / 0.02))`，每轮间隔20毫秒，即等待时长约为
        `max(1 秒, 终止宽限 + 1 秒)`：旧宿主的控制管道关闭后，Owner先SIGTERM、宽限期满再SIGKILL，
        多留的1秒用于Owner写终态回执。等待期间被取消时Lease保持最后一次成功迁移的状态。

        Args:
            process_id: 要确定结局的进程的Process ID。

        Returns:
            终态Lease：已是终态的原样返回；`prepared`记为`failed/launch_failed`；其余按回执投影，
            或记为`unknown/host_lost`。

        Raises:
            KernelError: `process_lease_not_found`；回执无法通过验证或迁移被存储拒绝时的错误。
        """
        lease = self._store.load(process_id)
        if lease.state in _TERMINAL_STATES:
            return lease
        handle = SupervisedProcess(
            self._store,
            lease,
            self._runs / str(process_id),
            lease.owner_identity,
        )
        if lease.state == "prepared":
            failed = _validated_lease(
                lease,
                state="failed",
                sequence=lease.sequence + 1,
                finished_at=datetime.now(UTC),
                stop_reason="launch_failed",
            )
            self._store.transition(lease, failed)
            return failed
        for _ in range(max(50, int((self._terminate_grace + 1) / 0.02))):
            await handle.refresh()
            if handle.lease.state in _TERMINAL_STATES:
                return handle.lease
            await asyncio.sleep(0.02)
        return handle._mark_unknown("host_lost")  # noqa: SLF001 - 恢复端无PID控制权限

    async def aclose(self) -> None:
        """关闭Supervisor：回收待命Owner，停止并等完它启动的全部进程，然后关闭Lease库。

        仍在运行的进程以`closed`原因终止，前台与后台生命周期的进程都一样。可重复调用。

        流程：置关闭标志（此后`start`以`process_closed`拒绝）→ 终止并回收尚未交出的待命Owner →
        并发关闭全部已登记的句柄（每个都等到终态）→ 关闭Lease库。某个句柄关闭失败时
        `asyncio.gather`抛出第一个错误，Lease库不会被关闭。

        Raises:
            KernelError: 某个句柄停止或等待时传出的错误。
        """
        if self._closed:
            return
        self._closed = True
        if self._standby is not None:
            await self._standby.aclose()
        handles = tuple(self._handles.values())
        if handles:
            await asyncio.gather(*(handle.aclose() for handle in handles))
        self._handles.clear()
        self._store.close()


class WindowsProcessSupervisor(PosixProcessSupervisor):
    """Windows上的Process Supervisor：流程与POSIX版相同，只替换平台相关的三步。

    替换的是能力探测、命令行物化（`cmd.exe`与`powershell.exe`调用方式）和Owner的启动方式（
    `windows_owner`，控制管道以句柄继承传递）。目标进程树由Owner用Job Object约束。没有待命Owner，
    每条命令现场启动。
    """

    def __init__(
        self,
        state_root: str | Path,
        *,
        terminate_grace_seconds: float = 0.5,
        output_redaction: OutputRedactionSource | None = None,
    ) -> None:
        """参数与错误同POSIX版，只是没有`standby_owner`，并且只能在Windows上构造。

        不调用父类构造函数：父类会拒绝非POSIX平台并探测POSIX能力。字段与父类一一对应，
        `_standby`保持类级默认值`None`。

        Args:
            state_root: 同POSIX版；Windows上按私有目录规则创建与核对。
            terminate_grace_seconds: 写入Start帧的终止宽限，取值 0 到 5 秒。Windows Owner直接
                终止整个Job，不使用它；它只影响`reconcile`等待终态回执的时长。
            output_redaction: 同POSIX版。

        Raises:
            KernelError: `process_platform_unsupported`（不是Windows）、`process_invalid_limits`、
                `process_state_invalid`、`process_store_version`、`process_capability_unavailable`。
        """
        if os.name != "nt":
            raise KernelError("process_platform_unsupported", "Windows Process Supervisor不可用")
        if not 0 <= terminate_grace_seconds <= 5:
            raise KernelError("process_invalid_limits", "Process终止宽限无效")
        self._root = _safe_state_root(state_root)
        self._runs = _safe_state_root(self._root / "runs")
        self._store = SQLiteProcessLeaseStore(self._root / "process-leases.db")
        self._terminate_grace = terminate_grace_seconds
        self._output_redaction = output_redaction
        self._platform = "windows"
        self._capability = probe_windows_process_capability()
        self._handles = {}
        self._closed = False

    def _probe_capability(self) -> ProcessCapabilityProbe:
        """重新探测Windows Owner能力（Job Object、ConPTY可用性与实现摘要）。

        Returns:
            当前的Windows Owner能力。

        Raises:
            KernelError: `process_capability_unavailable`，解释器、`cmd.exe`、`powershell.exe`
                或Owner源码无法取证。
        """
        return probe_windows_process_capability()

    def _materialize_argv(self, spec: ProcessSpec) -> tuple[str, ...]:
        """把Spec变成Windows命令行：argv原样使用，`cmd`与`powershell`交给PATH上找到的解释器。

        `cmd`调用为`cmd.exe /d /s /c <源码>`（`/d`不执行AutoRun注册表命令，`/s`按原样保留引号）；
        `powershell`调用为`powershell.exe -NoLogo -NoProfile -NonInteractive -Command <源码>`，
        不加载用户配置文件、不进入交互。

        Args:
            spec: 要运行的进程；`invocation`不是`argv`时合同保证`shell_source`不是`None`。

        Returns:
            交给Owner的`argv`，经`subprocess.list2cmdline`拼成的命令行不超过 32766 个字符。

        Raises:
            KernelError: `process_capability_unavailable`，找不到对应解释器（或调用方式是
                `posix_sh`）；`process_spec_invalid`，命令行超过CreateProcessW的长度上限。
        """
        if spec.invocation == "argv":
            argv = spec.argv
        else:
            assert spec.shell_source is not None
            source = spec.shell_source
            argv = ()
        if spec.invocation == "cmd":
            command = shutil.which("cmd.exe")
            if command is not None:
                argv = (command, "/d", "/s", "/c", source)
        elif spec.invocation == "powershell":
            powershell = shutil.which("powershell.exe")
            if powershell is not None:
                argv = (
                    powershell,
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    source,
                )
        if not argv:
            raise KernelError("process_capability_unavailable", "Windows Shell实现不可用")
        # CreateProcessW的`lpCommandLine`最长 32767 个UTF-16字符（含结尾NUL）。这里按Python字符
        # 计数，与UTF-16单元数只在BMP以外的字符上不同。
        if len(subprocess.list2cmdline(argv)) > 32766:
            raise KernelError("process_spec_invalid", "Windows命令行超过CreateProcessW上限")
        return argv

    def _spawn_owner(self, read_fd: int, run_directory: Path) -> subprocess.Popen[bytes]:
        """启动Windows Owner，只让它继承控制管道读端这一个句柄。

        Owner的环境只含解释器目录、System32与系统根，不继承宿主环境。句柄只在创建Owner的瞬间
        可继承，并通过`handle_list`限定继承范围。

        流程：
        1. 取控制管道读端对应的Win32句柄，放进`STARTUPINFO`的`handle_list`；
        2. 构造Owner的最小环境；
        3. 持有`_WINDOWS_SPAWN_LOCK`，把句柄设为可继承、启动Owner（新进程组，标准输入输出接到
           空设备），无论成败都在`finally`里把句柄恢复为不可继承。

        Args:
            read_fd: 控制管道读端的CRT描述符；Owner以`--control-handle`收到对应的Win32句柄值。
            run_directory: 本次运行的Run目录，以`--run-directory`传给Owner。

        Returns:
            新启动的Owner子进程。

        Raises:
            OSError: 解释器无法启动。
        """
        import msvcrt

        # 1. 只让Owner继承这一个句柄。
        handle = msvcrt.get_osfhandle(read_fd)  # type: ignore[attr-defined]
        startup = subprocess.STARTUPINFO()  # type: ignore[attr-defined]
        startup.lpAttributeList = {"handle_list": [handle]}
        # 2. Owner的最小环境：能找到解释器与系统DLL即可。
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        python_dir = str(Path(sys.executable).parent)
        system32 = str(Path(system_root) / "System32")
        owner_path = os.pathsep.join((python_dir, system32, system_root))
        owner_environment = {
            "PATH": owner_path,
            "SystemRoot": system_root,
            "WINDIR": system_root,
        }
        # 3. 可继承窗口只在锁内，结束后立即恢复为不可继承。
        with _WINDOWS_SPAWN_LOCK:
            os.set_handle_inheritable(handle, True)  # type: ignore[attr-defined]
            try:
                return subprocess.Popen(
                    (
                        sys.executable,
                        "-m",
                        "harnessix.processes.windows_owner",
                        "--control-handle",
                        str(handle),
                        "--run-directory",
                        str(run_directory),
                    ),
                    cwd=self._root,
                    env=owner_environment,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    startupinfo=startup,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,  # type: ignore[attr-defined]
                )
            finally:
                os.set_handle_inheritable(handle, False)  # type: ignore[attr-defined]
