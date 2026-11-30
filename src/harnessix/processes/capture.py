"""独立等待退出/管道终止；回调只保留有界前缀，不建立无界消息队列。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from collections.abc import Callable

from harnessix.processes.contracts import ProcessLimits, ProcessStream, StopReason


class _Stream:
    """一路输出流的有界捕获：只保留前`limit`字节，同时计量并摘要全部观察到的字节。"""

    def __init__(self, limit: int) -> None:
        """创建空的捕获状态。

        Args:
            limit: 保留前缀的字节上限，来自`ProcessLimits.stdout_bytes`或`stderr_bytes`。
        """
        self.limit = limit
        # 已保留的前缀，长度不超过`limit`。
        self.buffer = bytearray()
        # 已观察的总字节数（含未保留部分）。
        self.observed = 0
        # 全部已观察字节的SHA-256。
        self.digest = hashlib.sha256()
        # 管道正常读到结尾时置位。
        self.eof = False
        # 管道被`close_pipes`强制关闭时置位；之后的数据不计入，`eof`保持为假。
        self.forced = False

    def feed(self, data: bytes) -> None:
        """记入一段新读到的输出；管道已被强制关闭（`forced`）后到达的数据不再计入。

        Args:
            data: 新读到的字节；全部计入观察量与摘要，前缀只追加到`limit`为止。
        """
        if self.forced:
            return
        self.observed += len(data)
        self.digest.update(data)
        self.buffer.extend(data[: max(0, self.limit - len(self.buffer))])

    def result(self) -> ProcessStream:
        """把当前捕获状态固定为`ProcessStream`合同。

        Returns:
            前缀的Base64、保留与观察字节数、全部观察字节的SHA-256、是否截断与是否读到结尾。
        """
        return ProcessStream(
            data_base64=base64.b64encode(self.buffer).decode("ascii"),
            captured_bytes=len(self.buffer),
            observed_bytes=self.observed,
            observed_sha256=self.digest.hexdigest(),
            truncated=self.observed > len(self.buffer),
            eof=self.eof,
        )


class CaptureProtocol(asyncio.SubprocessProtocol):
    """一个直接子进程的asyncio协议：捕获stdout/stderr的有界前缀，并报告退出与管道关闭。

    每次运行创建一个实例，回调全部由事件循环调用。它自己不终止进程：输出总量达到上限或管道
    出错时只通过`stop`回调把原因告诉运行时，由运行时结束进程组。

    Attributes:
        exited: 子进程已被asyncio回收时完成。
        closed: 进程已退出且全部管道已关闭时完成。
        streams: 文件描述符1、2对应的两路捕获。
    """

    def __init__(self, limits: ProcessLimits, stop: Callable[[StopReason], None]) -> None:
        """在正在运行的事件循环里创建协议。

        Args:
            limits: 两路前缀各自的字节上限，以及触发停止的输出总量。
            stop: 需要停止进程时被调用，参数为`output_limit`或`io_error`；可能被多次调用。
        """
        loop = asyncio.get_running_loop()
        self.exited: asyncio.Future[None] = loop.create_future()
        self.closed: asyncio.Future[None] = loop.create_future()
        self.streams = {1: _Stream(limits.stdout_bytes), 2: _Stream(limits.stderr_bytes)}
        # `connection_made`之前为`None`。
        self.transport: asyncio.SubprocessTransport | None = None
        # 两路观察总字节数达到它时停止进程。
        self.threshold = limits.stop_output_bytes
        self.stop = stop

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """asyncio回调：保存子进程传输对象，供`close_pipes`取得各管道。

        Args:
            transport: asyncio为子进程创建的`SubprocessTransport`。
        """
        assert isinstance(transport, asyncio.SubprocessTransport)
        self.transport = transport

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        """asyncio回调：记入一段输出；两路观察总量达到上限时请求停止并立即关闭管道。

        Args:
            fd: 子进程一侧的描述符编号，1 是stdout，2 是stderr。
            data: 读到的字节。
        """
        self.streams[fd].feed(data)
        if sum(stream.observed for stream in self.streams.values()) >= self.threshold:
            self.stop("output_limit")
            self.close_pipes()

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        """asyncio回调：一路管道结束；只有正常读到结尾才记为EOF，出错时请求停止。

        Args:
            fd: 子进程一侧的描述符编号，1 或 2。
            exc: 读取出错时的异常；正常结束或被强制关闭时为`None`。
        """
        stream = self.streams[fd]
        stream.eof = exc is None and not stream.forced
        if exc is not None:
            self.stop("io_error")

    def process_exited(self) -> None:
        """asyncio回调：子进程已被回收，完成`exited`。"""
        if not self.exited.done():
            self.exited.set_result(None)

    def connection_lost(self, exc: Exception | None) -> None:
        """asyncio回调：进程与全部管道都已结束，完成`closed`；带异常结束时请求停止。

        Args:
            exc: Transport异常结束时的异常；正常结束时为`None`。
        """
        if exc is not None:
            self.stop("io_error")
        if not self.closed.done():
            self.closed.set_result(None)

    def close_pipes(self) -> None:
        """强制关闭尚未读到结尾的输出管道。

        两处使用：输出总量超限后停止读取；进程已退出而管道迟迟不关闭时结束等待。被关闭的流标记为
        `forced`：结果里`eof`为假，之后到达的数据不计入。可重复调用。
        """
        if self.transport is None:
            return
        for fd, stream in self.streams.items():
            if not stream.eof:
                stream.forced = True
                pipe = self.transport.get_pipe_transport(fd)
                if pipe is not None:
                    pipe.close()
