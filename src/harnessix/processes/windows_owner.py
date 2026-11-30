"""Windows Process owner worker；使用挂起创建和Job Object消除树归属竞态。

每个受监督进程对应一个Owner进程（`python -m harnessix.processes.windows_owner`），职责与POSIX Owner
相同：从控制管道读入Start帧、启动目标进程、把输出脱敏落盘、执行控制命令、到期或超出预算时终止进程
树，并把进程事实写成签名回执。Owner不经管道回话。

与POSIX实现的差别：
- 进程树的边界是Job Object。pipe模式下目标进程以挂起状态创建，加入Job后才恢复运行；ConPTY模式下
  Job在创建进程时指定。终止是直接终止整个Job，没有先TERM后KILL的两步，不使用Start帧里的
  `terminate_grace_seconds`；
- 控制管道和每路输出各由一个守护线程阻塞读取，经有界队列把事件交给主线程，stdin由另一个线程写
  入。只有主线程修改状态和发布回执；
- Job带`KILL_ON_JOB_CLOSE`：Owner进程退出时Job句柄关闭，进程树随之结束。

失联与故障语义：控制管道读到EOF时以`host_lost`终止进程树；控制帧无效、控制管道或stdin读写出错、
Job无法终止或出现未预期的异常时，最终回执是`unknown`。

进程退出码只用于诊断，Supervisor不依据它判断结果：0表示已写出回执；1表示事件循环异常并已尝试写
`unknown`回执；2表示参数、Run目录或Start帧无效而提前退出。
"""

from __future__ import annotations

import argparse
import os
import queue
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from pydantic import ValidationError

from harnessix.processes.owner_output import capture_process_streams
from harnessix.processes.owner_protocol import (
    MAX_OWNER_CONTROL_FRAME_BYTES,
    ProcessOwnerCommand,
    ProcessOwnerStart,
    decode_owner_start,
)
from harnessix.processes.owner_receipt import sign_owner_receipt, write_owner_receipt
from harnessix.processes.supervision_contracts import ProcessStopReason
from harnessix.processes.windows_conpty import (
    WindowsConPtyProcess,
    WindowsTtyInputNormalizer,
    spawn_conpty,
)
from harnessix.processes.windows_job import (
    CREATE_NEW_PROCESS_GROUP,
    CREATE_SUSPENDED,
    WindowsJobObject,
)
from harnessix.processes.windows_owner_observation import (
    configure_binary_output_reader,
    launch_failed_output_receipt,
    output_position,
)

# 每次从控制管道或输出管道读取的最大字节数（64 KiB）。
_READ_CHUNK_BYTES = 64 * 1024
# 输出有进展时，两份running回执之间的最短间隔，单位秒；限制回执签名与原子替换的频率。
_PROGRESS_INTERVAL_SECONDS = 0.25

# 读线程交给主线程的事件：（名称，数据）。名称是来源（control、stdout、stderr），或来源加`_eof`、
# `_error`后缀，另有`stdin_error`；只有不带后缀的事件带数据。
_Event = tuple[str, bytes | None]


def _close_descriptor(descriptor: int) -> None:
    """由FD当前所有者执行关闭；主线程不能抢占已移交控制读线程的FD。

    Args:
        descriptor: 要关闭的CRT文件描述符；关闭时的`OSError`被忽略。
    """
    try:
        os.close(descriptor)
    except OSError:
        pass


def _read_start(control_fd: int) -> tuple[ProcessOwnerStart, tuple[bytes, ...], bytearray]:
    """阻塞读到第一个换行为止，解析Start帧。

    Args:
        control_fd: 控制管道读端的CRT文件描述符（阻塞模式）。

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


def _safe_run_directory(value: str) -> Path:
    """核对Run目录存在，并且是绝对路径上的真实目录而不是符号链接；这里不检查所有者与访问控制。

    Run目录的私有访问控制由Supervisor创建它时保证（`state_directory._create_run_directory`）。

    Args:
        value: `--run-directory`的值。

    Returns:
        原样的路径对象。

    Raises:
        ValueError: 不是绝对路径、不是目录或是符号链接。
        OSError: 路径不存在或无法`lstat`。
    """
    path = Path(value)
    info = path.lstat()
    if not path.is_absolute() or not path.is_dir() or path.is_symlink() or not info:
        raise ValueError("invalid run directory")
    return path


class _Owner:
    """一个目标进程的看管者：读线程把事件送进队列，主线程在事件循环里处理到写出终态回执。

    实例拥有目标进程、它的Job Object和两个输出文件，`run`结束时全部释放。控制管道描述符在控制读
    线程启动之前归主线程关闭，启动之后归该线程关闭。读写线程只往队列放事件或从队列取数据；状态
    只由主线程修改。停止原因的规则与POSIX Owner相同，唯一例外见`_check_output_limit`。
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
            control_fd: 控制管道读端的文件描述符。
            initial_controls: 随Start帧一起读到的后续字节，交给控制读线程作为第一段数据。
            run_directory: 已核对过的Run目录。
            protected_values: 除注入的Secret之外，落盘前还要脱敏的原值。
        """
        self.request = request
        self.control_fd = control_fd
        # 主线程里尚未凑成完整一行的控制字节；超过单帧上限即按故障处理。
        self.initial_controls = bytearray()
        # 随Start帧读到的后续字节，交给控制读线程作为第一个事件。
        self._initial_remainder = initial_controls
        self.receipt_path = run_directory / "receipt.json"
        # 两路输出的捕获对象：先脱敏、再计量与摘要、最后写入`stdout.bin`与`stderr.bin`。
        self.stdout, self.stderr = capture_process_streams(run_directory, request, protected_values)
        # 两个队列都有界：事件队列满时读线程阻塞在put上；stdin队列满时不等待，直接以input_limit
        # 停止进程（见_queue_stdin）。
        self.events: queue.Queue[_Event] = queue.Queue(maxsize=64)
        # 待写的stdin分片；`None`是结束输入的标记。
        self.stdin_events: queue.Queue[bytes | None] = queue.Queue(maxsize=32)
        # 目标进程：pipe模式是`Popen`，ConPTY模式是`WindowsConPtyProcess`；`None`表示还没创建。
        self.process: subprocess.Popen[bytes] | WindowsConPtyProcess | None = None
        # 约束进程树的Job；`None`表示还没创建或已关闭。
        self.job: WindowsJobObject | None = None
        self.started_at: datetime | None = None
        # 最先到达的停止原因；只有`_check_output_limit`可以把`exited`改为`output_limit`。
        self.stop_reason: ProcessStopReason | None = None
        # 已发布回执的序号，每发布一份加 1。
        self.receipt_sequence = 0
        # 上一份回执发布时的单调时钟读数，单位秒。
        self.last_progress = 0.0
        # 上一份回执发布时的输出位置（`output_position`六元组），用于判断输出是否有进展。
        self.last_published_output = (0, 0, 0, 0, 0, 0)
        # 累计接受的stdin字节数，与`request.input_bytes`比较。
        self.stdin_accepted = 0
        # 已放入结束标记（或Spec就是`closed`）；之后收到的输入以`input_limit`停止。
        self.stdin_closed = request.stdin == "closed"
        # 仍未读到结尾的输出流名；为空且进程已退出时事件循环结束。
        self.streams_open = {"stdout", "stderr"}
        # 读写失败、Job无法终止或控制帧无效时置位；置位后最终回执是`unknown`。
        self.io_failed = False
        # 控制读线程是否已启动；启动之后控制描述符归它关闭。
        self._control_reader_started = False

    def run(self) -> int:
        """启动目标进程并看管到结束，返回Owner进程的退出码。

        目标进程没能创建时写`failed`回执；创建之后的启动步骤失败、或事件循环抛出任何异常时，
        终止Job并写`unknown`回执。前两种情况返回0，事件循环异常返回1。

        流程：
        1. `_launch`创建目标进程、启动读写线程并发布第一份running回执；失败时按上面的规则写回执、
           释放资源并返回0；
        2. `_event_loop`看管到结束并发布终态回执；
        3. 无论第2步如何结束，都在`finally`里关闭Job、ConPTY与输出文件。

        Returns:
            Owner进程的退出码：0表示正常写出了回执（包括`failed`与启动阶段的`unknown`），1表示
            事件循环异常、已尝试写`unknown`回执。
        """
        try:
            self._launch()
        except BaseException:
            if self.process is None:
                self._publish_failed()
            else:
                self.started_at = self.started_at or datetime.now(UTC)
                self._terminate_job()
                self._publish_unknown()
            self._close()
            return 0
        try:
            self._event_loop()
            return 0
        except BaseException:
            self.io_failed = True
            self._terminate_job()
            self._publish_unknown()
            return 1
        finally:
            self._close()

    def _launch(self) -> None:
        """创建目标进程并确认它在Job里，启动读写线程，然后发布第一份running回执。

        ConPTY模式由`spawn_conpty`在创建进程时指定Job；输出只有stdout一路，stderr立即以空流结
        束，stdin关闭时立刻发送控制台EOF。pipe模式以挂起状态创建进程，加入Job并恢复运行；加入失
        败时杀掉并回收这个还没运行过的进程，再把异常抛给`run`。

        pipe模式流程：
        1. 以`CREATE_SUSPENDED | CREATE_NEW_PROCESS_GROUP`创建进程（挂起，不接收宿主控制台的
           Ctrl+C），三路标准输入输出接管道或空设备，不继承其他句柄；
        2. 创建Job，`assign_suspended`加入并恢复进程；
        3. 记录开始时间，启动控制、stdout、stderr三个读线程与（stdin开启时）写线程；
        4. 发布第一份running回执。

        Raises:
            KernelError: ConPTY创建、Job创建或加入失败时的错误（见`spawn_conpty`与
                `WindowsJobObject.assign_suspended`）。
            OSError: 进程创建失败。
        """
        # ConPTY模式：进程创建时已在Job里。
        if self.request.terminal == "pty":
            conpty = spawn_conpty(
                self.request.argv,
                cwd=self.request.cwd,
                environment=self.request.environment,
                columns=self.request.columns,
                rows=self.request.rows,
            )
            self.process = conpty
            self.job = conpty.job
            self.started_at = datetime.now(UTC)
            self._start_reader("control", self.control_fd, self._initial_remainder)
            assert conpty.output_fd is not None
            self._start_reader("stdout", conpty.output_fd, bytearray())
            self.streams_open = {"stdout"}
            self.stderr.finish(self._remaining_output(), eof=True)
            if self.request.stdin == "pipe":
                threading.Thread(target=self._stdin_writer, daemon=True).start()
            else:
                conpty.signal_eof()
            self._publish("running")
            return
        # 1. pipe模式：挂起创建，加入Job之前目标不执行任何指令。
        flags = CREATE_SUSPENDED | CREATE_NEW_PROCESS_GROUP
        self.process = subprocess.Popen(
            self.request.argv,
            cwd=self.request.cwd,
            env=self.request.environment,
            stdin=subprocess.PIPE if self.request.stdin == "pipe" else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            close_fds=True,
            creationflags=flags,
        )
        # 2. 加入Job并恢复；失败时杀掉并回收这个从未运行过的进程。
        self.job = WindowsJobObject()
        try:
            self.job.assign_suspended(self.process.pid)
        except BaseException:
            try:
                self.process.kill()
            finally:
                self.process.wait()
            raise
        # 3～4. 启动读写线程，发布第一份running回执。
        self.started_at = datetime.now(UTC)
        self._start_reader("control", self.control_fd, self._initial_remainder)
        assert self.process.stdout is not None and self.process.stderr is not None
        self._start_reader("stdout", self.process.stdout.fileno(), bytearray())
        self._start_reader("stderr", self.process.stderr.fileno(), bytearray())
        if self.process.stdin is not None:
            threading.Thread(target=self._stdin_writer, daemon=True).start()
        self._publish("running")

    def _start_reader(self, name: str, descriptor: int, initial: bytearray) -> None:
        """为一个描述符启动守护读线程；pipe输出先切到二进制模式，避免CRT改写字节。

        Args:
            name: 事件来源名：`control`、`stdout`或`stderr`。
            descriptor: 要读取的CRT文件描述符。
            initial: 线程开始读取前先作为一个事件送出的字节；为空时不送。
        """
        configure_binary_output_reader(self.request.terminal, name, descriptor)
        reader = threading.Thread(
            target=self._reader,
            args=(name, descriptor, initial),
            daemon=True,
        )
        reader.start()
        # 只有start成功后移交控制FD归属，后续stdout/stderr读线程不能重置该事实。
        self._control_reader_started = self._control_reader_started or name == "control"

    def _reader(self, name: str, descriptor: int, initial: bytearray) -> None:
        """读线程主体：把读到的数据作为事件送给主线程，读到结尾或出错时送出对应事件后结束。

        控制管道的描述符由本线程在结束时关闭。事件队列满时`put`阻塞，直到主线程取走事件，
        所以读线程不会无界地缓存输出。

        Args:
            name: 事件来源名：`control`、`stdout`或`stderr`。
            descriptor: 要读取的CRT文件描述符（阻塞读取）。
            initial: 先送出的初始字节；为空时不送。
        """
        try:
            if initial:
                self.events.put((name, bytes(initial)))
            while True:
                data = os.read(descriptor, _READ_CHUNK_BYTES)
                if not data:
                    self.events.put((f"{name}_eof", None))
                    return
                self.events.put((name, data))
        except OSError:
            self.events.put((f"{name}_error", None))
        finally:
            if name == "control":
                _close_descriptor(descriptor)

    def _stdin_writer(self) -> None:
        """stdin写线程主体：逐段取出排队的输入写给目标进程，取到`None`时结束输入。

        ConPTY模式下先把字节改写成按键再写入，结束输入是发送控制台EOF而不是关闭管道；pipe模式下
        写入后立即flush，结束输入是关闭管道。写失败时向主线程送出`stdin_error`事件。
        """
        assert self.process is not None
        normalizer = WindowsTtyInputNormalizer()
        try:
            while (data := self.stdin_events.get()) is not None:
                if isinstance(self.process, WindowsConPtyProcess):
                    assert self.process.input_fd is not None
                    view = memoryview(normalizer.normalize(data))
                    while view:
                        written = os.write(self.process.input_fd, view)
                        view = view[written:]
                else:
                    assert self.process.stdin is not None
                    self.process.stdin.write(data)
                    self.process.stdin.flush()
            if isinstance(self.process, WindowsConPtyProcess):
                self.process.signal_eof()
            else:
                assert self.process.stdin is not None
                self.process.stdin.close()
        except OSError:
            self.events.put(("stdin_error", None))

    def _event_loop(self) -> None:
        """看管目标进程直到“已退出且各路输出都读到结尾”，再写终态回执。

        每轮：检查截止时间，最多处理一个事件（等待至多50毫秒），查询进程是否退出，输出有进展
        且距上一份回执足够久时发布running回执。目标进程自行退出时立即终止Job以清掉残留的后代
        进程，停止原因记为`exited`；ConPTY模式下进程退出后关闭伪控制台，使输出流结束。

        结束后：等待目标进程（已退出，立即返回），以`eof=True`结束仍未结束的输出捕获；
        `io_failed`已置位时发布`unknown`回执，否则发布`exited`回执，带退出码与停止原因。

        Raises:
            KernelError: 等待或查询ConPTY进程失败（`process_wait_failed`）；由`run`按`unknown`
                处理。
            OSError: 回执发布失败；同样由`run`处理。
        """
        assert self.process is not None and self.started_at is not None and self.job is not None
        # `deadline`：Start帧里的截止时间，Unix时间戳，单位秒（墙钟，与`time.time()`比较）。
        deadline = self.request.deadline.timestamp()
        while True:
            # 截止时间到达且还没有停止原因时，以`timeout`停止（立即终止Job）。
            if self.stop_reason is None and time.time() >= deadline:
                self._request_stop("timeout")
            # 最多等50毫秒取一个事件，让截止时间检查不被无事件的等待拖延。
            try:
                name, data = self.events.get(timeout=0.05)
                self._apply_event(name, data)
            except queue.Empty:
                pass
            # 目标自行退出：终止Job清掉残留的后代；ConPTY关闭伪控制台让输出读线程读到EOF。
            code = self.process.poll()
            if code is not None and self.stop_reason is None:
                self.stop_reason = "exited"
                self._terminate_job()
            if code is not None and isinstance(self.process, WindowsConPtyProcess):
                self.process.close_pseudoconsole()
            # 输出有进展且距上一份回执满`_PROGRESS_INTERVAL_SECONDS`时发布进度回执。
            if (
                self._output_position() != self.last_published_output
                and time.monotonic() - self.last_progress >= _PROGRESS_INTERVAL_SECONDS
            ):
                self._publish("running")
            # 进程已退出且各路输出都已收尾时结束循环。
            if code is not None and not self.streams_open:
                break
        code = self.process.wait()
        self._finish_streams(eof=True)
        if self.io_failed:
            self._publish_unknown()
        else:
            self._publish("exited", returncode=code, stop_reason=self.stop_reason or "exited")

    def _apply_event(self, name: str, data: bytes | None) -> None:
        """在主线程里处理一个事件。

        - `control`：追加到控制缓冲并执行已完整的控制帧；
        - `control_eof`：Supervisor一侧已关闭管道，以`host_lost`停止；
        - `stdout`、`stderr`：交给对应的捕获对象，再检查输出预算；
        - `<流>_eof`、`<流>_error`：结束这一路捕获（出错时记为没有读到结尾），检查输出预算，从
          `streams_open`里移除；出错时再置位`io_failed`并以`io_error`停止；
        - 其他（`control_error`、`stdin_error`与未知事件）：置位`io_failed`并以`io_error`停止，
          最终回执为`unknown`。

        Args:
            name: 事件名，取值见`_Event`的说明。
            data: 事件带的字节；只有`control`、`stdout`、`stderr`带数据，其余为`None`。
        """
        if name == "control":
            assert data is not None
            self.initial_controls.extend(data)
            self._consume_controls()
        elif name == "control_eof":
            self._request_stop("host_lost")
        elif name in {"stdout", "stderr"}:
            assert data is not None
            stream = self.stdout if name == "stdout" else self.stderr
            stream.feed(data, self._remaining_output())
            self._check_output_limit()
        elif name in {"stdout_eof", "stderr_eof", "stdout_error", "stderr_error"}:
            stream_name, _, ending = name.partition("_")
            stream = self.stdout if stream_name == "stdout" else self.stderr
            stream.finish(self._remaining_output(), eof=ending == "eof")
            self._check_output_limit()
            self.streams_open.discard(cast(Literal["stdout", "stderr"], stream_name))
            if ending == "error":  # 读线程出错：这个流已收尾（未到结尾），按I/O失败停止
                self.io_failed = True
                self._request_stop("io_error")
        else:  # control_error、stdin_error与未知事件
            self.io_failed = True
            self._request_stop("io_error")

    def _consume_controls(self) -> None:
        """执行缓冲里已完整到达的控制帧。

        缓冲超过单帧上限、帧不符合合同，或在没有ConPTY时收到resize，都按故障处理，最终回执为
        `unknown`。
        """
        if len(self.initial_controls) > MAX_OWNER_CONTROL_FRAME_BYTES:
            self.io_failed = True
            self._request_stop("cleanup_failed")
            return
        while b"\n" in self.initial_controls:
            line, remainder = self.initial_controls.split(b"\n", 1)
            self.initial_controls = bytearray(remainder)
            try:
                command = ProcessOwnerCommand.model_validate_json(line)
            except (ValidationError, ValueError, TypeError):
                self.io_failed = True
                self._request_stop("cleanup_failed")
                return
            if command.operation == "stop":
                assert command.reason is not None
                self._request_stop(command.reason)
            elif command.operation == "resize":
                if not isinstance(self.process, WindowsConPtyProcess):
                    self.io_failed = True
                    self._request_stop("cleanup_failed")
                else:
                    assert command.columns is not None and command.rows is not None
                    self.process.resize(command.columns, command.rows)
            elif command.operation == "close_stdin":
                self._close_stdin()
            else:
                self._queue_stdin(command.data())

    def _queue_stdin(self, data: bytes) -> None:
        """把一段输入排给写线程；stdin已关闭、累计超过输入预算或队列已满时以`input_limit`停止。

        Args:
            data: 控制帧里解码出的输入字节；累计字节数先于入队计入`stdin_accepted`。
        """
        if self.stdin_closed or self.stdin_accepted + len(data) > self.request.input_bytes:
            self._request_stop("input_limit")
            return
        self.stdin_accepted += len(data)
        try:
            self.stdin_events.put_nowait(data)
        except queue.Full:
            self._request_stop("input_limit")

    def _close_stdin(self) -> None:
        """在已排队的输入之后放入结束标记；写线程写完前面的数据后结束输入。"""
        if self.stdin_closed:
            return
        self.stdin_closed = True
        try:
            self.stdin_events.put_nowait(None)
        except queue.Full:
            self._request_stop("input_limit")

    def _request_stop(self, reason: ProcessStopReason) -> None:
        """记录停止原因并立即终止Job；已有停止原因时什么都不做。

        Windows没有先TERM后KILL的两步，Start帧里的终止宽限不使用。

        Args:
            reason: 停止原因，例如`timeout`、`cancelled`、`closed`、`host_lost`、`input_limit`、
                `io_error`、`cleanup_failed`。
        """
        if self.stop_reason is None:
            self.stop_reason = reason
            self._terminate_job()

    def _terminate_job(self) -> None:
        """终止Job里的全部进程；失败时置位`io_failed`，最终回执因此是`unknown`。"""
        if self.job is None:
            return
        try:
            self.job.terminate()
        except BaseException:
            self.io_failed = True

    def _remaining_output(self) -> int:
        """两路输出合计还能落盘的字节数。

        Returns:
            `request.output_bytes`减去两路已落盘字节数，不小于 0；单位是脱敏后的字节。
        """
        return max(0, self.request.output_bytes - self.stdout.persisted - self.stderr.persisted)

    def _check_output_limit(self) -> None:
        """输出超过预算时以`output_limit`停止。

        pipe模式下原始字节与脱敏后的字节各自与预算比较，任一超过即触发。与其他停止原因不同，
        它可以覆盖已经记下的`exited`。
        """
        raw_exceeded = self.request.terminal == "pipe" and (
            self.stdout.raw_observed + self.stderr.raw_observed > self.request.output_bytes
        )
        published_exceeded = self.stdout.observed + self.stderr.observed > self.request.output_bytes
        if (raw_exceeded or published_exceeded) and self.stop_reason in {None, "exited"}:
            # EOF刷出的保护占位符也受原预算约束；正常退出不能覆盖限额事实。
            self.stop_reason = "output_limit"
            self._terminate_job()

    def _output_position(self) -> tuple[int, int, int, int, int, int]:
        """返回两路输出当前的进度六元组，用于判断自上一份回执以来是否有新输出。

        Returns:
            stdout的原始字节数、脱敏后观察字节数、落盘字节数，以及stderr的同样三项。
        """
        return output_position(self.stdout, self.stderr)

    def _finish_streams(self, *, eof: bool) -> None:
        """结束仍未结束的输出捕获；`eof`为假用于故障路径，表示没有正常读到结尾。

        Args:
            eof: 写入各流捕获结果的“已读到结尾”标志。
        """
        if "stdout" in self.streams_open:
            self.stdout.finish(self._remaining_output(), eof=eof)
            self.streams_open.discard("stdout")
        if "stderr" in self.streams_open:
            self.stderr.finish(self._remaining_output(), eof=eof)
            self.streams_open.discard("stderr")

    def _publish(
        self,
        state: Literal["running", "exited"],
        *,
        returncode: int | None = None,
        stop_reason: ProcessStopReason | None = None,
    ) -> None:
        """把输出文件刷盘后，签名并原子发布一份running或exited回执。

        pipe模式发布带原始观察的v2回执，ConPTY模式发布v1回执。

        Args:
            state: `running`（进度回执）或`exited`（终态回执，带结束时间）。
            returncode: 目标进程的退出码；只有`exited`时给出。
            stop_reason: 最先到达的停止原因；只有`exited`时给出。

        Raises:
            OSError: 刷盘或回执发布失败。
            KernelError: Windows回执发布失败时的错误（见`windows_receipt.publish_owner_receipt`）。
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
        """目标进程没能创建：发布`failed`回执（原因`launch_failed`）。"""
        self._finish_streams(eof=True)
        receipt = launch_failed_output_receipt(self.request, self.stdout, self.stderr)
        write_owner_receipt(self.receipt_path, receipt)

    def _publish_unknown(self) -> None:
        """发布`unknown`回执（原因`cleanup_failed`）：Owner无法保证进程树已经清理。"""
        self._finish_streams(eof=False)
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

    def _close(self) -> None:
        """关闭Job（仍在其中的进程随之终止）、ConPTY句柄和输出文件。

        控制管道描述符只在控制读线程没有启动过时由这里关闭，否则归读线程。
        """
        if self.job is not None:
            self.job.close()
            self.job = None
        if isinstance(self.process, WindowsConPtyProcess):
            self.process.close()
        if not self._control_reader_started:
            _close_descriptor(self.control_fd)
        self.stdout.close()
        self.stderr.close()


def _control_descriptor(handle: int) -> int:
    """把继承来的控制管道句柄包装成只读的CRT文件描述符。

    包装后句柄的所有权移交CRT，关闭描述符即关闭句柄。

    Args:
        handle: Supervisor经`--control-handle`传来的控制管道读端句柄数值。

    Returns:
        只读的CRT文件描述符。

    Raises:
        ValueError: 不是Windows。
        OSError: 句柄无效。
    """
    if os.name != "nt":
        raise ValueError("Windows owner requires Windows")
    import msvcrt

    return int(msvcrt.open_osfhandle(handle, os.O_RDONLY))  # type: ignore[attr-defined]


def _run(control_handle: int, run_directory: str) -> int:
    """核对Run目录、读入Start帧并运行Owner，返回进程退出码。

    Run目录的名称必须等于Start帧里的Process ID。这些检查都在创建目标进程之前完成，任何一项
    不满足即返回2。

    流程：平台是Windows且句柄值为正 → 核对Run目录 → 把句柄包装成描述符 → 阻塞读取并解析
    Start帧 → Run目录名等于Process ID → 交给`_Owner.run`。前五步失败都返回2，不写回执，也不
    创建目标进程。

    Args:
        control_handle: 继承来的控制管道读端句柄数值。
        run_directory: Supervisor创建好的Run目录。

    Returns:
        Owner进程的退出码：2表示参数、Run目录或Start帧无效；否则是`_Owner.run`的返回值（0或1）。
    """
    if os.name != "nt" or control_handle <= 0:
        return 2
    try:
        directory = _safe_run_directory(run_directory)
        descriptor = _control_descriptor(control_handle)
        request, protected_values, remainder = _read_start(descriptor)
        if directory.name != str(request.process_id):
            raise ValueError("run directory does not match process id")
        return _Owner(request, descriptor, remainder, directory, protected_values).run()
    except (OSError, ValueError, ValidationError):
        return 2


def main() -> None:
    """命令行入口，以`_run`的返回值作为进程退出码。

    参数：`--control-handle H`（继承来的控制管道读端句柄的数值）与`--run-directory DIR`（已由
    Supervisor创建的Run目录）。
    """
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--control-handle", required=True, type=int)
    parser.add_argument("--run-directory", required=True)
    arguments = parser.parse_args()
    raise SystemExit(_run(arguments.control_handle, arguments.run_directory))


if __name__ == "__main__":
    main()
