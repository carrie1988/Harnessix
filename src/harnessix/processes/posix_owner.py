"""POSIX Process owner worker；仅由受信Supervisor以私有控制管道启动。

每个受监督进程对应一个Owner进程（`python -m harnessix.processes.posix_owner`）。Owner从控制管道读入
Start帧，在新的会话与进程组里启动目标进程，之后独自负责：读取输出并脱敏落盘；执行Supervisor下发的
stdin、resize与stop命令；在截止时间或预算耗尽时终止整个进程组；把进程事实写成签名回执（Run目录的
`receipt.json`）。Owner不经管道回话，回执是它唯一的输出。

失联与故障语义：
- 控制管道读到EOF（Supervisor退出或被杀）时，以`host_lost`终止进程组，写出终态回执后退出；
- 目标进程自行退出后，同一进程组里残留的后代进程会被终止；进程组清空、输出读完才写终态回执；
- 控制帧无效、信号被系统拒绝或出现未预期的异常时，写`unknown`回执，表示无法保证进程树已清理；
- Linux上目标进程设置了父进程死亡信号：Owner被杀时目标进程收到SIGKILL。

本模块不负责：判断命令是否获得批准、读写Lease库、解析Secret。这些都在Supervisor一侧完成，Owner只
执行Start帧里已经确定的内容。

进程退出码只用于诊断，Supervisor不依据它判断结果：0表示已写出回执；1表示事件循环异常并已尝试写
`unknown`回执；2表示参数、Run目录或Start帧无效而提前退出。
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import os
import pty
import selectors
import signal
import struct
import subprocess
import sys
import termios
import time
from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from pydantic import ValidationError

from harnessix.processes.owner_output import (
    capture_process_streams,
    launch_failed_output_receipt,
    output_limit_exceeded,
    output_position,
)
from harnessix.processes.owner_protocol import (
    MAX_OWNER_CONTROL_FRAME_BYTES,
    ProcessOwnerCommand,
    ProcessOwnerStart,
    decode_owner_start,
)
from harnessix.processes.owner_receipt import sign_owner_receipt, write_owner_receipt
from harnessix.processes.supervision_contracts import ProcessStopReason

# 输出有进展时，两份running回执之间的最短间隔。
_PROGRESS_INTERVAL_SECONDS = 0.25
# 每次从控制管道或输出管道读取的最大字节数。
_READ_CHUNK_BYTES = 64 * 1024
# 脱离进程组的后代（setsid）占着输出管道时最多再读这么久（与HostProcessRuntime的pipe_drain_seconds
# 默认值相同，ADR 0038）。
_PIPE_DRAIN_SECONDS = 0.5


def _read_start(control_fd: int) -> tuple[ProcessOwnerStart, tuple[bytes, ...], bytearray]:
    """阻塞读到第一个换行为止，解析Start帧。

    Returns:
        启动请求、输出保护原值，以及Start帧之后已经读到的字节（可能是紧随其后的控制命令）。

    Raises:
        ValueError: 管道在Start帧完整之前关闭、帧超过上限，或内容不符合合同
            （含`pydantic.ValidationError`）。
    """
    buffer = bytearray()
    while b"\n" not in buffer:
        chunk = os.read(control_fd, min(_READ_CHUNK_BYTES, MAX_OWNER_CONTROL_FRAME_BYTES + 1))
        if not chunk:
            raise ValueError("control closed before start")
        buffer.extend(chunk)
        if len(buffer) > MAX_OWNER_CONTROL_FRAME_BYTES:
            raise ValueError("start frame too large")
    line, remainder = buffer.split(b"\n", 1)
    request, protected_values = decode_owner_start(bytes(line))
    return request, protected_values, bytearray(remainder)


def _target_preexec(slave_fd: int | None, expected_parent: int) -> None:
    """在fork之后、exec之前于子进程内执行：建立新会话，并把目标进程的存活绑定到Owner。

    新会话使目标进程成为进程组组长（组ID等于PID），Owner此后只按组发信号。Linux上设置父进程死亡
    信号；设置之后再核对父进程仍是Owner，覆盖Owner恰好在设置之前死亡的情况。PTY模式下把从端设为
    控制终端。
    """
    os.setsid()
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, signal.SIGKILL) != 0:  # PR_SET_PDEATHSIG
            os._exit(126)
        if os.getppid() != expected_parent:
            os._exit(126)
    if slave_fd is not None:
        fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)


def _set_terminal_size(descriptor: int, columns: int, rows: int) -> None:
    fcntl.ioctl(descriptor, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))


def _group_exists(pid: int) -> bool:
    """探测进程组是否还有成员；探测被系统拒绝时按仍存在处理（参见`_signal_group`）。"""
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _signal_group(pid: int, number: int) -> bool:
    """向进程组发信号；调用方须先poll回收已退出的组长。

    macOS对只剩未回收僵尸的进程组，killpg（含探测信号0）返回EPERM而不是ESRCH；子进程收到SIGTERM
    后已退出、事件循环尚未poll时，已停止的进程会被误判为清理失败（2026-11-10 CI macOS复现）。
    回收后组内若无其他成员，killpg按ESRCH报告组已不存在。
    """
    try:
        os.killpg(pid, number)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return True


class _PipeDrain:
    """根进程已退出时判断能否收尾：进程组结束且管道都关闭；管道还开着就最多再读_PIPE_DRAIN_SECONDS。"""

    def __init__(self) -> None:
        self._since: float | None = None

    def settled(self, pid: int, streams_open: Collection[str]) -> bool:
        if _group_exists(pid):
            return False
        if not streams_open:
            return True
        self._since = self._since or time.monotonic()
        return time.monotonic() - self._since >= _PIPE_DRAIN_SECONDS


def _safe_run_directory(value: str) -> Path:
    """核对Run目录是绝对路径上的真实目录（不是符号链接）、属于当前用户并且只有属主可访问。

    回执和落盘输出都写在这里，所以在创建目标进程之前检查；不满足时抛出`ValueError`或`OSError`。
    """
    path = Path(value)
    info = path.lstat()
    if not path.is_absolute() or not path.is_dir() or path.is_symlink():
        raise ValueError("invalid run directory")
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("unsafe run directory")
    return path


class _Owner:
    """一个目标进程的看管者：单线程selector事件循环，从启动到写出终态回执。

    实例拥有目标进程（及其进程组）、控制管道读端、PTY主端或输出管道，以及两个输出文件；`run`结束时
    全部释放。停止原因只记录最先到达的那一个（`stop_reason`）；`io_failed`一旦置位，最终回执就是
    `unknown`而不是`exited`。
    """

    def __init__(
        self,
        request: ProcessOwnerStart,
        control_fd: int,
        initial_controls: bytearray,
        run_directory: Path,
        protected_values: tuple[bytes, ...] = (),
    ) -> None:
        """创建两个输出文件并初始化状态；不启动目标进程。

        Args:
            request: 已通过合同校验的启动请求。
            control_fd: 控制管道读端。
            initial_controls: 随Start帧一起读到的后续字节，作为控制缓冲的初值。
            run_directory: 已核对过的Run目录。
            protected_values: 除注入的Secret之外，落盘前还要脱敏的原值。
        """
        self.request = request
        self.control_fd = control_fd
        self.controls = initial_controls
        self.run_directory = run_directory
        self.receipt_path = run_directory / "receipt.json"
        self.stdout, self.stderr = capture_process_streams(run_directory, request, protected_values)
        self.selector = selectors.DefaultSelector()
        self.process: subprocess.Popen[bytes] | None = None
        self.master_fd: int | None = None
        self.stdin_fd: int | None = None
        self.stdin_pending = bytearray()
        self.stdin_accepted = 0
        self.stdin_closed = request.stdin == "closed"
        self.stdin_close_requested = False
        self.started_at: datetime | None = None
        self.stop_reason: ProcessStopReason | None = None
        self.stop_started: float | None = None
        self.kill_sent = False
        self.control_open = True
        self.streams_open: set[Literal["stdout", "stderr"]] = set()
        self.receipt_sequence = 0
        self.last_progress = 0.0
        self.last_published_output = (0, 0, 0, 0, 0, 0)
        self.io_failed = False

    def run(self) -> int:
        """启动目标进程并看管到结束，返回Owner进程的退出码。

        目标进程没能创建时写`failed`回执；创建之后的启动步骤失败、或事件循环抛出任何异常时，
        杀死进程组并写`unknown`回执。前两种情况返回0，事件循环异常返回1。
        """
        try:
            self._launch()
        except (OSError, ValueError, subprocess.SubprocessError):
            if self.process is None:
                self._publish_failed()
            else:
                self.started_at = self.started_at or datetime.now(UTC)
                self._emergency_cleanup()
                self._publish_unknown()
                self._close_all()
            return 0
        try:
            self._event_loop()
            return 0
        except BaseException:
            self.io_failed = True
            self._request_stop("cleanup_failed")
            self._emergency_cleanup()
            self._publish_unknown()
            return 1
        finally:
            self._close_all()

    def _launch(self) -> None:
        """创建目标进程、登记要监听的描述符，并发布第一份running回执。

        PTY模式下stdout与stderr共用从端，合并为stdout一路，stderr立即以空流结束；stdin开启时
        经主端写入。pipe模式下三路各用独立管道。
        """
        os.set_blocking(self.control_fd, False)
        self.selector.register(self.control_fd, selectors.EVENT_READ, "control")
        parent_pid = os.getpid()
        if self.request.terminal == "pty":
            master, slave = pty.openpty()
            self.master_fd = master
            _set_terminal_size(master, self.request.columns, self.request.rows)
            os.set_blocking(master, False)
            stdin: int = slave if self.request.stdin == "pipe" else subprocess.DEVNULL
            try:
                self.process = subprocess.Popen(
                    self.request.argv,
                    cwd=self.request.cwd,
                    env=self.request.environment,
                    stdin=stdin,
                    stdout=slave,
                    stderr=slave,
                    shell=False,
                    close_fds=True,
                    preexec_fn=lambda: _target_preexec(slave, parent_pid),
                )
            finally:
                os.close(slave)
            self.stdin_fd = master if self.request.stdin == "pipe" else None
            self.streams_open.add("stdout")
            self.selector.register(master, selectors.EVENT_READ, "stdout")
            self.stderr.finish(self._remaining_output(), eof=True)
        else:
            self.process = subprocess.Popen(
                self.request.argv,
                cwd=self.request.cwd,
                env=self.request.environment,
                stdin=subprocess.PIPE if self.request.stdin == "pipe" else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                close_fds=True,
                preexec_fn=lambda: _target_preexec(None, parent_pid),
            )
            assert self.process.stdout is not None and self.process.stderr is not None
            for raw_name, stream in (
                ("stdout", self.process.stdout),
                ("stderr", self.process.stderr),
            ):
                name = cast(Literal["stdout", "stderr"], raw_name)
                os.set_blocking(stream.fileno(), False)
                self.streams_open.add(name)
                self.selector.register(stream.fileno(), selectors.EVENT_READ, name)
            if self.process.stdin is not None:
                self.stdin_fd = self.process.stdin.fileno()
                os.set_blocking(self.stdin_fd, False)
        self.started_at = datetime.now(UTC)
        self._publish("running")

    def _event_loop(self) -> None:
        """看管目标进程直到“组长已退出、输出已读完、进程组已清空”三者同时成立，再写终态回执。

        每轮依次：检查截止时间，必要时把SIGTERM升级为SIGKILL，处理就绪的控制帧、stdin与输出，
        回收组长，输出有进展且距上一份回执足够久时发布running回执。组长自行退出而组内还有后代
        时向组发SIGTERM，停止原因仍记为`exited`。
        """
        assert self.process is not None and self.started_at is not None
        deadline, drain = self.request.deadline.timestamp(), _PipeDrain()
        while True:
            now = time.time()
            if self.stop_reason is None and now >= deadline:
                self._request_stop("timeout")
            self._escalate_if_needed()
            for key, mask in self.selector.select(0.05):
                if key.data == "control":
                    self._read_controls()
                elif key.fd == self.stdin_fd and mask & selectors.EVENT_WRITE:
                    self._flush_stdin()
                    if not mask & selectors.EVENT_READ:
                        continue
                    self._read_stream(key.fd, "stdout")
                elif key.data == "stdin":
                    self._flush_stdin()
                elif mask & selectors.EVENT_READ:
                    self._read_stream(key.fd, key.data)
            code = self.process.poll()
            if code is not None and self.stop_reason is None:
                self.stop_reason = "exited"
                if _group_exists(self.process.pid):
                    self.stop_started = time.monotonic()
                    _signal_group(self.process.pid, signal.SIGTERM)
            if (
                self._output_position() != self.last_published_output
                and time.monotonic() - self.last_progress >= _PROGRESS_INTERVAL_SECONDS
            ):
                self._publish("running")
            if code is not None and drain.settled(self.process.pid, self.streams_open):
                break
        self._finish_streams(eof=not self.streams_open)
        code = self.process.wait()
        if self.io_failed or self.stop_reason == "cleanup_failed":
            self._publish_unknown()
        else:
            self._publish("exited", returncode=code, stop_reason=self.stop_reason or "exited")

    def _read_controls(self) -> None:
        """读入并执行已完整到达的控制帧。

        读到EOF说明Supervisor一侧已关闭管道，以`host_lost`停止进程；缓冲超过单帧上限或帧不符合
        合同时按故障处理，最终回执为`unknown`。
        """
        try:
            data = os.read(self.control_fd, _READ_CHUNK_BYTES)
        except BlockingIOError:
            return
        if not data:
            self.control_open = False
            self.selector.unregister(self.control_fd)
            self._request_stop("host_lost")
            return
        self.controls.extend(data)
        if len(self.controls) > MAX_OWNER_CONTROL_FRAME_BYTES:
            self.io_failed = True
            self._request_stop("cleanup_failed")
            return
        while b"\n" in self.controls:
            line, remainder = self.controls.split(b"\n", 1)
            self.controls = bytearray(remainder)
            try:
                command = ProcessOwnerCommand.model_validate_json(line)
            except (ValidationError, ValueError, TypeError):
                self.io_failed = True
                self._request_stop("cleanup_failed")
                return
            self._apply(command)

    def _apply(self, command: ProcessOwnerCommand) -> None:
        """执行一条控制命令。

        没有PTY时收到resize按故障处理；stdin已关闭或累计输入超过预算时以`input_limit`停止进程，
        超出的数据不写入。
        """
        if command.operation == "stop":
            assert command.reason is not None
            self._request_stop(command.reason)
        elif command.operation == "close_stdin":
            self._close_stdin()
        elif command.operation == "resize":
            if self.master_fd is None:
                self.io_failed = True
                self._request_stop("cleanup_failed")
            else:
                assert command.columns is not None and command.rows is not None
                _set_terminal_size(self.master_fd, command.columns, command.rows)
        else:
            payload = command.data()
            if self.stdin_closed or self.stdin_accepted + len(payload) > self.request.input_bytes:
                self._request_stop("input_limit")
                return
            self.stdin_accepted += len(payload)
            self.stdin_pending.extend(payload)
            self._watch_stdin()

    def _watch_stdin(self) -> None:
        """有待写的stdin数据时监听可写；PTY主端已为读输出登记过，只追加可写事件。"""
        if self.stdin_fd is None or not self.stdin_pending:
            return
        try:
            key = self.selector.get_key(self.stdin_fd)
        except KeyError:
            self.selector.register(self.stdin_fd, selectors.EVENT_WRITE, "stdin")
        else:
            self.selector.modify(self.stdin_fd, key.events | selectors.EVENT_WRITE, key.data)

    def _flush_stdin(self) -> None:
        """非阻塞地写出待写的stdin数据；写完后撤销可写监听，并执行此前推迟的关闭请求。"""
        if self.stdin_fd is None or not self.stdin_pending:
            return
        try:
            written = os.write(self.stdin_fd, self.stdin_pending)
        except BlockingIOError:
            return
        except OSError:
            self.io_failed = True
            self._request_stop("io_error")
            return
        del self.stdin_pending[:written]
        if not self.stdin_pending:
            if self.master_fd == self.stdin_fd:
                self.selector.modify(self.stdin_fd, selectors.EVENT_READ, "stdout")
            else:
                self.selector.unregister(self.stdin_fd)
            if self.stdin_close_requested:
                self.stdin_close_requested = False
                self._close_stdin()

    def _close_stdin(self) -> None:
        """关闭目标进程的stdin；还有数据待写时推迟到写完之后。

        PTY模式下stdin与输出共用主端，不能关闭描述符，改为写入EOT（0x04）；pipe模式下直接关闭
        管道写端。
        """
        if self.stdin_closed:
            return
        if self.stdin_pending:
            self.stdin_close_requested = True
            return
        self.stdin_closed = True
        if self.stdin_fd is None:
            return
        if self.master_fd == self.stdin_fd:
            try:
                os.write(self.stdin_fd, b"\x04")
            except OSError:
                pass
        else:
            try:
                self.selector.unregister(self.stdin_fd)
            except KeyError:
                pass
            os.close(self.stdin_fd)
            self.stdin_fd = None

    def _read_stream(self, descriptor: int, name: Literal["stdout", "stderr"]) -> None:
        """读一段输出交给捕获对象；读到结尾时关闭这一路，输出超过预算时以`output_limit`停止。

        PTY主端在从端全部关闭后读取会得到EIO，这里按读到结尾处理。其他读取错误置位`io_failed`
        并以`io_error`停止，这一路保持打开。
        """
        try:
            data = os.read(descriptor, _READ_CHUNK_BYTES)
        except BlockingIOError:
            return
        except OSError as error:
            if self.master_fd == descriptor and error.errno == errno.EIO:
                data = b""
            else:
                self.io_failed = True
                self._request_stop("io_error")
                return
        if data:
            stream = self.stdout if name == "stdout" else self.stderr
            stream.feed(data, self._remaining_output())
            if output_limit_exceeded(self.request, self.stdout, self.stderr):
                self._request_stop("output_limit")
            return
        self._close_stream(descriptor, name, eof=True)

    def _close_stream(
        self, descriptor: int, name: Literal["stdout", "stderr"], *, eof: bool
    ) -> None:
        """停止监听一路输出并结束它的捕获；PTY主端在这里关闭。

        结束捕获会放出脱敏窗口里暂留的尾部，所以之后要再检查一次输出预算。
        """
        try:
            self.selector.unregister(descriptor)
        except KeyError:
            pass
        if self.master_fd == descriptor:
            os.close(descriptor)
            self.master_fd = None
            self.stdin_fd = None
        stream = self.stdout if name == "stdout" else self.stderr
        stream.finish(self._remaining_output(), eof=eof)
        if output_limit_exceeded(self.request, self.stdout, self.stderr):
            self._request_stop("output_limit")
        self.streams_open.discard(name)

    def _finish_streams(self, *, eof: bool) -> None:
        """结束两路输出的捕获；`eof`为假用于故障路径，表示没有正常读到结尾。"""
        for name in tuple(self.streams_open):
            descriptor = self._stream_descriptor(name)
            if descriptor is not None:
                self._close_stream(descriptor, name, eof=eof)
        if not self.stdout.eof and "stdout" not in self.streams_open:
            self.stdout.finish(self._remaining_output(), eof=eof)
        if not self.stderr.eof and "stderr" not in self.streams_open:
            self.stderr.finish(self._remaining_output(), eof=eof)
        if output_limit_exceeded(self.request, self.stdout, self.stderr):
            self._request_stop("output_limit")

    def _stream_descriptor(self, name: Literal["stdout", "stderr"]) -> int | None:
        if self.master_fd is not None:
            return self.master_fd if name == "stdout" else None
        if self.process is None:
            return None
        stream = self.process.stdout if name == "stdout" else self.process.stderr
        return None if stream is None or stream.closed else stream.fileno()

    def _remaining_output(self) -> int:
        """两路输出合计还能落盘的字节数。"""
        return max(0, self.request.output_bytes - self.stdout.persisted - self.stderr.persisted)

    def _output_position(self) -> tuple[int, int, int, int, int, int]:
        return output_position(self.stdout, self.stderr)

    def _request_stop(self, reason: ProcessStopReason) -> None:
        """记录停止原因并向进程组发SIGTERM；已有停止原因时什么都不做。

        信号被系统拒绝时置位`io_failed`，最终回执因此是`unknown`。
        """
        if self.stop_reason is not None:
            return
        self.stop_reason = reason
        if self.process is not None:
            self.stop_started = time.monotonic()
            self.process.poll()  # 见_signal_group：先回收已退出的组长
            if not _signal_group(self.process.pid, signal.SIGTERM):
                self.io_failed = True

    def _escalate_if_needed(self) -> None:
        """SIGTERM发出满宽限期后进程组仍在，就发一次SIGKILL。"""
        if (
            self.process is None
            or self.stop_started is None
            or self.kill_sent
            or time.monotonic() - self.stop_started < self.request.terminate_grace_seconds
        ):
            return
        self.process.poll()  # 见_signal_group：先回收已退出的组长
        if _group_exists(self.process.pid):
            self.kill_sent = True
            if not _signal_group(self.process.pid, signal.SIGKILL):
                self.io_failed = True

    def _publish(
        self,
        state: Literal["running", "exited"],
        *,
        returncode: int | None = None,
        stop_reason: ProcessStopReason | None = None,
    ) -> None:
        """把输出文件刷盘后，签名并原子发布一份running或exited回执。

        先刷盘再发布：回执引用的落盘前缀必须已经持久。pipe模式发布带原始观察的v2回执，
        PTY模式发布v1回执。
        """
        assert self.process is not None and self.started_at is not None
        self.stdout.sync()
        self.stderr.sync()
        self.receipt_sequence += 1
        receipt = sign_owner_receipt(
            process_id=self.request.process_id,
            owner_identity=self.request.owner_identity,
            state=state,
            sequence=self.receipt_sequence,
            owner_token=self.request.owner_token,
            pid=self.process.pid,
            started_at=self.started_at,
            finished_at=datetime.now(UTC) if state == "exited" else None,
            returncode=returncode,
            stop_reason=stop_reason,
            stdout=self.stdout.observation(),
            stderr=self.stderr.observation(),
            raw_stdout=self.stdout.raw_observation() if self.request.terminal == "pipe" else None,
            raw_stderr=self.stderr.raw_observation() if self.request.terminal == "pipe" else None,
        )
        write_owner_receipt(self.receipt_path, receipt)
        self.last_progress = time.monotonic()
        self.last_published_output = self._output_position()

    def _publish_failed(self) -> None:
        """目标进程没能创建：发布`failed`回执（原因`launch_failed`）并释放全部资源。"""
        self._finish_streams(eof=True)
        self.stdout.sync()
        self.stderr.sync()
        receipt = launch_failed_output_receipt(self.request, self.stdout, self.stderr)
        write_owner_receipt(self.receipt_path, receipt)
        self._close_all()

    def _publish_unknown(self) -> None:
        """发布`unknown`回执（原因`cleanup_failed`）：Owner无法保证进程树已经清理。"""
        self._finish_streams(eof=False)
        self.stdout.sync()
        self.stderr.sync()
        self.receipt_sequence += 1
        receipt = sign_owner_receipt(
            process_id=self.request.process_id,
            owner_identity=self.request.owner_identity,
            state="unknown",
            sequence=max(1, self.receipt_sequence),
            owner_token=self.request.owner_token,
            pid=None if self.process is None else self.process.pid,
            started_at=self.started_at,
            finished_at=datetime.now(UTC),
            stop_reason="cleanup_failed",
            stdout=self.stdout.observation(),
            stderr=self.stderr.observation(),
            raw_stdout=self.stdout.raw_observation() if self.request.terminal == "pipe" else None,
            raw_stderr=self.stderr.raw_observation() if self.request.terminal == "pipe" else None,
        )
        write_owner_receipt(self.receipt_path, receipt)

    def _emergency_cleanup(self) -> None:
        """故障路径的最后手段：向进程组发SIGKILL，并最多等2秒回收组长。"""
        if self.process is None:
            return
        _signal_group(self.process.pid, signal.SIGKILL)
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.io_failed = True

    def _close_all(self) -> None:
        """关闭selector、控制管道、PTY主端和两个输出文件。"""
        self.selector.close()
        for descriptor in (self.control_fd, self.master_fd):
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
        self.master_fd = None
        self.stdin_fd = None
        self.stdout.close()
        self.stderr.close()


def _run(control_fd: int, run_directory: str | None, runs_directory: str | None = None) -> int:
    """run_directory为None时是待命启动（ADR 0168 D6）。

    待命启动先等Start帧，再按其中的Process ID在runs_directory下定位运行目录。
    两种启动对运行目录做同一组检查，都在创建目标进程之前完成。
    """
    if os.name != "posix" or control_fd < 3 or (run_directory is None) == (runs_directory is None):
        return 2
    try:
        directory = None if run_directory is None else _safe_run_directory(run_directory)
        request, protected_values, remainder = _read_start(control_fd)
        if directory is None:
            assert runs_directory is not None
            directory = _safe_run_directory(str(Path(runs_directory) / str(request.process_id)))
        if directory.name != str(request.process_id):
            raise ValueError("run directory does not match process id")
        return _Owner(request, control_fd, remainder, directory, protected_values).run()
    except (OSError, ValueError, ValidationError):
        return 2


def main() -> None:
    """命令行入口，以`_run`的返回值作为进程退出码。

    参数：`--control-fd N`（继承来的控制管道读端），以及`--run-directory DIR`（现场启动，目录已由
    Supervisor创建）与`--runs-directory DIR`（待命启动，目录在收到Start帧后确定）二者之一。
    """
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--control-fd", required=True, type=int)
    location = parser.add_mutually_exclusive_group(required=True)
    location.add_argument("--run-directory")
    location.add_argument("--runs-directory")
    arguments = parser.parse_args()
    raise SystemExit(_run(arguments.control_fd, arguments.run_directory, arguments.runs_directory))


if __name__ == "__main__":
    main()
