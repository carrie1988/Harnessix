"""Agent SDK的子进程传输：启动App Server子进程，经它的stdin与stdout收发JSON-RPC帧。

内部三个对象各管一件事：`_RequestCapacity`限制未决请求数，`_ResponseRouter`按JSON-RPC id把
Response交还给等待它的请求，`_ChildProcess`拥有子进程及其标准流；`SubprocessAgentTransport`
把它们编排成`AgentTransport`。

本模块不负责：协议方法与握手（见`agent_client`）、断线后的重连与命令重发、子进程自己启动的
后代进程。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from pydantic import ValidationError

from harnessix.protocol.contracts import ProtocolLimits
from harnessix.sdk.errors import AgentSDKError
from harnessix.sdk.response import _decode_response


def _frame_id(frame: bytes) -> str | int:
    """从出站请求帧里取出JSON-RPC id，用来登记等待它的Response。

    Args:
        frame: 调用方要发送的一行请求帧。

    Returns:
        请求的id：字符串或整数（不接受布尔值）。

    Raises:
        AgentSDKError: `invalid_request`——帧不是有效的UTF-8 JSON、顶层不是对象，
            或没有字符串/整数类型的`id`。
    """
    try:
        wire = json.loads(frame)
    except json.JSONDecodeError, UnicodeDecodeError:
        raise AgentSDKError("invalid_request", "Request不是有效JSON") from None
    if not isinstance(wire, dict):
        raise AgentSDKError("invalid_request", "Request必须是JSON对象")
    request_id = wire.get("id")
    if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
        raise AgentSDKError("invalid_request", "Request缺少有效JSON-RPC id")
    return request_id


# 子进程的输出流结束、又没有在stderr报告原因时的固定失败说明。
_STREAM_CLOSED = "App Server输出流已经关闭"
# 服务端在stderr报告的错误码必须是这个形状（小写字母开头，其后最多63个小写字母、数字或下划线），
# 否则整条报告不采用。
_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _reported_error(stderr_tail: bytes) -> str | None:
    """提取服务端退出前写在stderr最后一行的公开错误；不是固定形状的内容一律不外传。

    服务端启动失败时把`{"code","message","retryable"}`写到stderr的最后一行后退出（消息是面向用户的公
    开文案）。客户端据此在“输出流已经关闭”之外给出原因，例如Provider Key无效。

    Args:
        stderr_tail: 保留下来的stderr尾部字节（最多64 KiB），按UTF-8解码，无法解码的字节被替换。

    Returns:
        “说明（错误码）”形式的文本；最后一行不是恰好含这三个键的JSON对象，或错误码、
        说明不符合`_is_public_report`时返回`None`。
    """

    lines = stderr_tail.decode("utf-8", "replace").strip().splitlines()
    try:
        document = json.loads(lines[-1]) if lines else None
    except ValueError:
        return None
    if not isinstance(document, dict) or set(document) != {"code", "message", "retryable"}:
        return None
    code, message = document["code"], document["message"]
    if not _is_public_report(code, message):
        return None
    return f"{message}（{code}）"


def _is_public_report(code: object, message: object) -> bool:
    """判断错误码与说明是否符合可以外传的固定形状。

    错误码匹配`_ERROR_CODE`；说明是1到300个字符的字符串，且不含控制字符（码位小于32）。

    Args:
        code: stderr报告里的`code`值。
        message: stderr报告里的`message`值。

    Returns:
        两项都符合时返回真；否则返回假。
    """
    return (
        isinstance(code, str)
        and isinstance(message, str)
        and _ERROR_CODE.fullmatch(code) is not None
        and 0 < len(message) <= 300
        and not any(ord(character) < 32 for character in message)
    )


@dataclass(frozen=True, slots=True)
class SubprocessTransportSnapshot:
    """子进程传输的资源快照，供诊断用；不含命令行、请求身份与stderr正文。

    Attributes:
        state: `not_started`（尚未启动子进程）、`running`、`exited`（子进程已退出）、`failed`
            （传输已记录失败）、`closing`、`closed`之一。
        max_pending_requests: 未决请求数上限。
        pending_requests: 正在等待Response的请求数。
        abandoned_requests: 调用方已取消、Response尚未到达的请求数；它们仍占用未决名额。
        stderr_tail_bytes: 已保留的子进程stderr尾部字节数。
        failure_code: 传输记录的第一个失败的错误码；没有失败时为`None`。
    """

    state: str
    max_pending_requests: int
    pending_requests: int
    abandoned_requests: int
    stderr_tail_bytes: int
    failure_code: str | None


class _RequestCapacity:
    """未决请求的名额：等待Response的请求与已取消、Response未到的请求共用同一上限。

    传输失效后，正在排队与之后到来的调用都立即得到传输的失败原因，不再占用名额。
    """

    def __init__(self, limit: int) -> None:
        """创建有`limit`个名额的计数信号量。

        Args:
            limit: 未决请求数上限，1到1024。
        """
        self._slots = asyncio.BoundedSemaphore(limit)
        self._unavailable = asyncio.Event()

    def mark_unavailable(self) -> None:
        """传输已经失效：唤醒所有正在排队等名额的调用，由它们的可用性检查报告失败。"""
        self._unavailable.set()

    def release(self, count: int = 1) -> None:
        """归还`count`个名额。

        Args:
            count: 归还的名额数，默认1。

        Raises:
            ValueError: 归还后超过初始名额数（`BoundedSemaphore`的保护，说明记账出错）。
        """
        for _ in range(count):
            self._slots.release()

    async def reserve(self, check_available: Callable[[], None]) -> None:
        """等到一个名额并占用它。

        同时等待“拿到名额”与“传输失效”两件事，先发生的一件结束等待；然后调用`check_available`，
        传输已失效时它抛出失败原因。被取消或`check_available`抛出时不占用名额：
        已经到手的名额会归还。

        Args:
            check_available: 传输失效时抛出错误的检查；拿到名额之前调用一次。

        Raises:
            AgentSDKError: `check_available`抛出的传输失败原因。
            asyncio.CancelledError: 等待期间调用方被取消。
        """
        acquired = asyncio.create_task(self._slots.acquire(), name="harnessix-sdk-request-slot")
        unavailable = asyncio.create_task(
            self._unavailable.wait(), name="harnessix-sdk-unavailable"
        )
        transferred = False
        try:
            await asyncio.wait((acquired, unavailable), return_when=asyncio.FIRST_COMPLETED)
            check_available()
            await acquired
            transferred = True
        finally:
            if not acquired.done():
                acquired.cancel()
            if not unavailable.done():
                unavailable.cancel()
            await asyncio.gather(acquired, unavailable, return_exceptions=True)
            # 取名额的任务可能在被取消之前已经拿到名额；没有交给调用方的名额要归还。
            if not transferred and _has_acquired(acquired):
                self._slots.release()


def _has_acquired(acquire_task: asyncio.Task[bool]) -> bool:
    """判断取名额的任务是否已经成功拿到名额（正常结束且结果为`True`）。

    Args:
        acquire_task: 执行`BoundedSemaphore.acquire()`的任务。

    Returns:
        任务已完成、没有被取消、没有异常且结果为真时返回真；否则返回假。
    """
    return (
        acquire_task.done()
        and not acquire_task.cancelled()
        and acquire_task.exception() is None
        and acquire_task.result()
    )


class _ResponseRouter:
    """按JSON-RPC id把Response交还给等待它的请求；拥有未决Future、已放弃请求的身份与名额，
    不拥有子进程。

    状态：每个已登记的id要么在`pending`（等待Response），要么在`abandoned`（调用方已取消、
    Response未到）；Response到达、请求撤销或传输失败时离开这两个集合并归还名额。
    传输失败后（`failure`非空）不再接受新请求。只在一个事件循环里使用。

    Attributes:
        max_message_bytes: 单条Response的最大字节数。
        pending: 正在等待Response的请求id到Future的映射。
        abandoned: 调用方已取消、Response尚未到达的请求id。
        failure: 传输记录的第一个失败（错误码，说明）；没有失败时为`None`。
    """

    def __init__(self, max_message_bytes: int, max_pending_requests: int) -> None:
        """创建空的路由表与名额。

        Args:
            max_message_bytes: 单条Response的最大字节数。
            max_pending_requests: 未决请求数上限。
        """
        self.max_message_bytes = max_message_bytes
        self.pending: dict[str | int, asyncio.Future[bytes]] = {}
        self.abandoned: set[str | int] = set()
        self.failure: tuple[str, str] | None = None
        self._capacity = _RequestCapacity(max_pending_requests)

    def fail(self, code: str, message: str) -> None:
        """把传输记为失败并结清全部未决状态；只记住第一次的原因，可以重复调用。

        所有等待中的请求以该错误结束，已放弃的身份清空，它们占用的名额全部归还，
        排队等名额的调用被唤醒。

        Args:
            code: 失败的错误码，例如`server_closed`、`invalid_response`。
            message: 失败的说明。
        """
        if self.failure is None:
            self.failure = (code, message)
        self._capacity.mark_unavailable()
        for future in self.pending.values():
            if not future.done():
                future.set_exception(AgentSDKError(code, message))
        self._capacity.release(len(self.pending) + len(self.abandoned))
        self.pending.clear()
        self.abandoned.clear()

    def raise_if_failed(self) -> None:
        """传输已记录失败时，以当时的错误码与说明抛出`AgentSDKError`；没有失败时什么都不做。

        Raises:
            AgentSDKError: 传输记录的第一个失败。
        """
        if self.failure is not None:
            raise AgentSDKError(*self.failure)

    async def reserve(self) -> None:
        """为一个新请求占用一个未决名额；名额用尽时等待，传输失效时抛出失败原因。

        Raises:
            AgentSDKError: 传输已记录的失败。
        """
        await self._capacity.reserve(self.raise_if_failed)

    def register(self, request_id: str | int) -> asyncio.Future[bytes]:
        """登记一个请求并返回等待其Response的Future；调用之前必须已经`reserve`到名额。

        Args:
            request_id: 请求的JSON-RPC id。

        Returns:
            Response到达时以原始帧字节完成的Future；传输失败时以`AgentSDKError`完成。

        Raises:
            AgentSDKError: `duplicate_request_id`——同id的请求还在等待，或已放弃但Response未到；
                此时名额已归还。
        """
        if request_id in self.pending or request_id in self.abandoned:
            self._capacity.release()
            raise AgentSDKError("duplicate_request_id", "存在相同id的未决Request")
        future: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        return future

    def abandon(self, request_id: str | int, future: asyncio.Future[bytes]) -> None:
        """调用方取消了等待：请求转为“已放弃”，名额继续占用，直到它迟到的Response到达或传输失效。

        请求可能已经发出，Response仍会到来；记住它的id，迟到的Response才不会被当成未知id而判定连接损
        坏。

        Args:
            request_id: 被取消的请求id。
            future: 该请求的Future，在这里被取消。
        """
        if self.pending.pop(request_id, None) is not None:
            future.cancel()
            self.abandoned.add(request_id)

    def discard(self, request_id: str | int, future: asyncio.Future[bytes]) -> None:
        """请求没有发出或以错误结束：撤销登记并归还名额。

        Args:
            request_id: 要撤销的请求id；已不在等待中时不做任何事。
            future: 该请求的Future，在这里被取消。
        """
        if self.pending.pop(request_id, None) is not None:
            future.cancel()
            self._capacity.release()

    def _deliver(self, response_id: str | int | None, response: bytes) -> bool:
        """把一条Response交给等待它的请求，并归还它占用的名额。

        已放弃请求的迟到Response只归还名额、丢弃正文。id缺失或不属于任何未决、已放弃的请求时，
        把传输记为`invalid_response`失败并返回`False`，读取循环随之结束。

        Args:
            response_id: 解码出的Response id；`None`表示Response的id为null。
            response: Response的原始帧字节。

        Returns:
            交付成功或丢弃了迟到Response时为`True`；传输因此失败时为`False`。
        """
        if response_id is None:
            self.fail("invalid_response", "App Server Response缺少有效id")
            return False
        if response_id in self.abandoned:
            self.abandoned.remove(response_id)
            self._capacity.release()
            return True
        future = self.pending.pop(response_id, None)
        if future is None:
            self.fail("invalid_response", "App Server返回了未知Response id")
            return False
        self._capacity.release()
        if not future.done():
            future.set_result(response)
        return True

    async def read(
        self,
        process: asyncio.subprocess.Process,
        closed_message: Callable[[], Awaitable[str]] | None = None,
    ) -> None:
        """stdout的唯一读取循环：逐行解码Response，按id交还给等待它的请求，直到流结束或出错。

        循环无论因何结束都把传输记为失败，使所有等待者得到结果：流正常结束记`server_closed`
        （`closed_message`可以给出子进程退出前报告的原因）；Response不合协议、id未知或超过字节上限记
        `invalid_response`；读取被取消或出现I/O错误记`server_closed`。已放弃请求的迟到Response只归还
        名额，正文丢弃。

        Args:
            process: 已启动的子进程。
            closed_message: 流正常结束时用来生成失败说明的回调；省略时用固定说明。
        """
        assert process.stdout is not None
        try:
            while response := await process.stdout.readline():
                decoded = _decode_response(response, max_message_bytes=self.max_message_bytes)
                if not self._deliver(decoded.id, response):
                    return
        except asyncio.CancelledError:
            self.fail("server_closed", "App Server响应读取已经停止")
            raise
        except AgentSDKError as error:
            self.fail(error.code, error.message)
        except ValueError:
            self.fail("invalid_response", "App Server Response超过字节上限")
        except OSError, RuntimeError:
            self.fail("server_closed", "App Server响应读取失败")
        else:
            message = _STREAM_CLOSED if closed_message is None else await closed_message()
            self.fail("server_closed", message)


class _ChildProcess:
    """拥有App Server子进程、它的标准流写锁与两个后台任务（stdout读取、stderr收集）。

    由`SubprocessAgentTransport`创建并独占；子进程只启动一次，`shutdown`负责回收。
    只在一个事件循环里使用。

    Attributes:
        command: 启动子进程的命令行。
        max_message_bytes: 单条Response的最大字节数，也决定stdout读取缓冲上限（多1个字节）。
        router: 交付Response的路由。
        process: 已启动的子进程；尚未启动时为`None`。
        start_lock: 串行化启动与关闭时读取`process`的锁，保证只启动一次。
        write_lock: 串行化stdin写入的锁，保证帧不交错。
        reader_task: stdout读取任务；尚未启动时为`None`。
        stderr_task: stderr收集任务；尚未启动时为`None`。
        stderr_tail: 保留的stderr尾部，最多64 KiB（65536字节）。
    """

    def __init__(
        self, command: tuple[str, ...], max_message_bytes: int, router: _ResponseRouter
    ) -> None:
        """记录命令与上限；不启动子进程。

        Args:
            command: 启动App Server的命令行，非空。
            max_message_bytes: 单条Response的最大字节数。
            router: 交付Response的路由。
        """
        self.command = command
        self.max_message_bytes = max_message_bytes
        self.router = router
        self.process: asyncio.subprocess.Process | None = None
        self.start_lock = asyncio.Lock()
        self.write_lock = asyncio.Lock()
        self.reader_task: asyncio.Task[None] | None = None
        self.stderr_task: asyncio.Task[None] | None = None
        self.stderr_tail = bytearray()

    async def start(self, closed: bool) -> asyncio.subprocess.Process:
        """按需启动子进程（只启动一次）并返回它，同时启动stdout读取与stderr收集任务。

        Args:
            closed: 传输是否已经关闭；已关闭时不再启动。

        Returns:
            正在运行（或已退出但尚未回收）的子进程。

        Raises:
            AgentSDKError: `server_closed`——传输已经关闭；`server_start_failed`——无法启动子进程；
                或传输此前记录的失败。
        """
        async with self.start_lock:
            if closed:
                raise AgentSDKError("server_closed", "App Server传输已经关闭")
            self.router.raise_if_failed()
            if self.process is None:
                try:
                    self.process = await asyncio.create_subprocess_exec(
                        *self.command,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        limit=self.max_message_bytes + 1,
                        # Windows上的默认编码随系统语言变化，会读错UTF-8编码的命令输出与文件。
                        env={**os.environ, "PYTHONUTF8": "1"},
                    )
                except OSError:
                    raise AgentSDKError("server_start_failed", "App Server子进程启动失败") from None
                self.reader_task = asyncio.create_task(
                    self.router.read(self.process, self._closed_message),
                    name="harnessix-sdk-reader",
                )
                self.stderr_task = asyncio.create_task(
                    self._drain_stderr(self.process), name="harnessix-sdk-stderr"
                )
            return self.process

    async def _closed_message(self) -> str:
        """生成输出流关闭时的失败说明：服务端退出前在stderr报告了公开错误就带上原因。

        最多等待1 秒让stderr收集任务读完，再从stderr尾部提取报告。

        Returns:
            “App Server已退出：说明（错误码）”；没有可外传的报告时为`_STREAM_CLOSED`。
        """

        if self.stderr_task is not None:
            # 服务端已经关闭stdout，stderr通常随即读完；最多等1秒。
            await asyncio.wait((self.stderr_task,), timeout=1)
        reported = _reported_error(bytes(self.stderr_tail))
        return _STREAM_CLOSED if reported is None else f"App Server已退出：{reported}"

    async def _drain_stderr(self, process: asyncio.subprocess.Process) -> None:
        """持续读走子进程的stderr（每次最多4096字节），只保留最后64 KiB，
        供进程退出后提取它报告的错误；
        读到EOF时结束。

        持续读走是为了不让子进程因stderr管道写满而阻塞。

        Args:
            process: 已启动的子进程。
        """
        assert process.stderr is not None
        while chunk := await process.stderr.read(4096):
            self.stderr_tail.extend(chunk)
            if len(self.stderr_tail) > 65_536:
                del self.stderr_tail[:-65_536]

    async def write(self, process: asyncio.subprocess.Process, frame: bytes) -> None:
        """把一帧完整写入子进程的stdin；写入逐帧串行，帧不会交错。

        Args:
            process: 已启动的子进程。
            frame: 要写入的一行帧（含行尾换行）。

        Raises:
            AgentSDKError: `server_closed`——子进程已退出或写入失败；或传输此前记录的失败。
        """
        assert process.stdin is not None
        async with self.write_lock:
            self.router.raise_if_failed()
            if process.returncode is not None:
                raise AgentSDKError("server_closed", "App Server已经退出")
            try:
                process.stdin.write(frame)
                await process.stdin.drain()
            except BrokenPipeError, ConnectionResetError, OSError:
                raise AgentSDKError("server_closed", "App Server输入流写入失败") from None

    async def shutdown(self, graceful_seconds: float, terminate_seconds: float) -> None:
        """回收子进程：关闭stdin让服务端自行退出，必要时终止、强制杀死，再等后台任务结束。

        子进程从未启动时什么也不做。

        Args:
            graceful_seconds: 关闭stdin后等待子进程自行退出的时间。
            terminate_seconds: 发出终止信号后等待退出的时间，之后强制杀死。
        """
        async with self.start_lock:
            process = self.process
        if process is None:
            return
        async with self.write_lock:
            if process.stdin is not None:
                process.stdin.close()
                try:
                    await process.stdin.wait_closed()
                except BrokenPipeError, ConnectionResetError, OSError:
                    pass
        await _wait_for_exit(process, graceful_seconds, terminate_seconds)
        if self.reader_task is not None:
            await asyncio.gather(self.reader_task, return_exceptions=True)
        if self.stderr_task is not None:
            await self.stderr_task


async def _wait_for_exit(
    process: asyncio.subprocess.Process,
    graceful_seconds: float,
    terminate_seconds: float,
) -> None:
    """等子进程退出：先等`graceful_seconds`，超时则发终止信号并再等`terminate_seconds`，
    仍未退出则强制杀死并等到它退出。

    Args:
        process: 要回收的子进程。
        graceful_seconds: 自行退出的等待时间，单位秒。
        terminate_seconds: 发出终止信号后的等待时间，单位秒。
    """
    try:
        async with asyncio.timeout(graceful_seconds):
            await process.wait()
    except TimeoutError:
        if process.returncode is None:
            process.terminate()
        try:
            async with asyncio.timeout(terminate_seconds):
                await process.wait()
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.wait()


class SubprocessAgentTransport:
    """通过子进程的stdin与stdout同App Server通信的Transport。

    生命周期：构造时不启动进程；第一次`exchange`或`notify`时启动子进程，此后一直复用它；
    `close()`关闭stdin让服务端自行退出，超时后终止，再超时后强制杀死。一个对象只对应一个子进程：
    子进程退出或应答不合协议之后，传输进入失败状态，之后的调用都抛出`AgentSDKError`，
    需要新建对象才能重新连接。

    并发：可以同时发出多个请求，Response按JSON-RPC id交还给各自的调用，到达顺序不必与发出顺序相同。
    未决请求数不超过`max_pending_requests`，达到上限时新的`exchange`排队等待；调用方已取消、
    Response尚未到达的请求同样计入，所以服务端一直不应答时新请求会被挡住，直到关闭传输。
    只在创建它的事件循环里使用。

    子进程的stderr被持续读走（只保留最后64 KiB）；输出流关闭时，
    若服务端在stderr最后一行报告了`{"code","message","retryable"}`形状的公开错误，
    失败说明里会带上它。只回收直接启动的子进程，不负责它的后代进程。

    Attributes:
        max_message_bytes: 单条Response的最大字节数。
        max_pending_requests: 未决请求数上限。
        graceful_shutdown_timeout_seconds: `close()`关闭stdin后等待子进程自行退出的时间，单位秒。
        terminate_timeout_seconds: 发出终止信号后等待退出的时间，单位秒，之后强制杀死。

    Example:
        把传输交给`AgentClient`，由客户端负责关闭（`server_command`是启动App Server的命令行）：

            client = AgentClient(SubprocessAgentTransport(server_command))
            try:
                await client.initialize()
                ...
            finally:
                await client.close()
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        max_message_bytes: int = 1_048_576,
        max_pending_requests: int = 64,
        graceful_shutdown_timeout_seconds: float = 10.0,
        terminate_timeout_seconds: float = 5.0,
    ) -> None:
        """创建传输；不启动子进程。

        Args:
            command: 启动App Server的命令行（程序及其参数），不能为空。
            max_message_bytes: 单条Response的最大字节数（4096到8388608），超过即判定连接损坏；
                不应小于握手时协商的消息上限。
            max_pending_requests: 未决请求数上限（1到1024）。
            graceful_shutdown_timeout_seconds: `close()`关闭stdin后等待子进程自行退出的时间。
            terminate_timeout_seconds: 发出终止信号后等待退出的时间，之后强制杀死。

        Raises:
            ValueError: 命令为空、上限越界，或超时不是正数。
        """
        if not command:
            raise ValueError("App Server命令不能为空")
        try:
            limits = ProtocolLimits(
                max_message_bytes=max_message_bytes,
                max_pending_requests=max_pending_requests,
            )
        except ValidationError:
            raise ValueError("App Server传输限制无效") from None
        if graceful_shutdown_timeout_seconds <= 0 or terminate_timeout_seconds <= 0:
            raise ValueError("App Server关闭超时必须大于零")
        self.max_message_bytes = limits.max_message_bytes
        self.max_pending_requests = limits.max_pending_requests
        self.graceful_shutdown_timeout_seconds = graceful_shutdown_timeout_seconds
        self.terminate_timeout_seconds = terminate_timeout_seconds
        self._router = _ResponseRouter(self.max_message_bytes, self.max_pending_requests)
        self._child = _ChildProcess(tuple(command), self.max_message_bytes, self._router)
        self._close_lock = asyncio.Lock()
        self._close_task: asyncio.Task[None] | None = None
        self._closed = False

    def snapshot(self) -> SubprocessTransportSnapshot:
        """返回传输当前的状态与资源占用（见`SubprocessTransportSnapshot`）；只读，不做I/O。

        Returns:
            状态按以下顺序判定：已调用`close()`时为`closing`（回收未完成）或`closed`；
            已记录失败时为`failed`；尚未启动子进程时为`not_started`；子进程仍在运行为`running`，
            否则为`exited`。
        """
        if self._closed:
            state = "closed" if self._close_task and self._close_task.done() else "closing"
        elif self._router.failure is not None:
            state = "failed"
        elif self._child.process is None:
            state = "not_started"
        elif self._child.process.returncode is None:
            state = "running"
        else:
            state = "exited"
        return SubprocessTransportSnapshot(
            state=state,
            max_pending_requests=self.max_pending_requests,
            pending_requests=len(self._router.pending),
            abandoned_requests=len(self._router.abandoned),
            stderr_tail_bytes=len(self._child.stderr_tail),
            failure_code=None if self._router.failure is None else self._router.failure[0],
        )

    async def exchange(self, frame: bytes) -> tuple[bytes, ...]:
        """发送一条请求帧并等待同id的Response（实现`AgentTransport.exchange`）。

        第一次调用时启动子进程；未决请求数达到上限时先等待名额。调用被取消时请求可能已经发出：
        它的名额保留到迟到的Response到达，那条Response被丢弃。

        Args:
            frame: 一行编码好的请求帧，必须带字符串或整数id。

        Returns:
            只含一条Response帧的元组。

        Raises:
            AgentSDKError: `invalid_request`——帧不是带有效id的JSON对象；
                `duplicate_request_id`——同id的请求尚未结束；`server_start_failed`——无法启动子进程；
                `server_closed`——传输已关闭、子进程已退出或读写失败；
                `invalid_response`——服务端的应答不合协议（此后传输不能再用）。
            asyncio.CancelledError: 调用方取消了等待。
        """
        # 步骤：取id → 按需启动子进程 → 占用名额 → 登记 → 写出 → 等待Response。
        # `asyncio.shield`保证调用方取消只结束等待，Future由路由在Response到达时完成或在`abandon`里
        # 取消。
        request_id = _frame_id(frame)
        process = await self._child.start(self._closed)
        await self._router.reserve()
        future = self._router.register(request_id)
        try:
            if self._closed:
                raise AgentSDKError("server_closed", "App Server传输正在关闭")
            await self._child.write(process, frame)
            return (await asyncio.shield(future),)
        except asyncio.CancelledError:
            self._router.abandon(request_id, future)
            raise
        except BaseException:
            self._router.discard(request_id, future)
            raise

    async def notify(self, frame: bytes) -> None:
        """发送一条通知帧，不等待应答（实现`AgentTransport.notify`）；必要时先启动子进程。

        Args:
            frame: 一行编码好的通知帧。

        Raises:
            AgentSDKError: `server_closed`或`server_start_failed`，含义同`exchange`。
        """
        process = await self._child.start(self._closed)
        if self._closed:
            raise AgentSDKError("server_closed", "App Server传输正在关闭")
        await self._child.write(process, frame)

    async def close(self) -> None:
        """关闭传输并回收子进程（实现`AgentTransport.close`）；可以重复调用，也可以并发调用。

        第一次调用使所有未决请求以`server_closed`结束，并启动唯一的回收任务。调用方取消对`close()`的
        等待只取消等待本身，回收继续进行；再次调用可以等到同一次回收完成。
        """
        async with self._close_lock:
            if self._close_task is None:
                self._closed = True
                self._router.fail("server_closed", "App Server传输已经关闭")
                self._close_task = asyncio.create_task(
                    self._child.shutdown(
                        self.graceful_shutdown_timeout_seconds,
                        self.terminate_timeout_seconds,
                    ),
                    name="harnessix-sdk-close",
                )
            close_task = self._close_task
        await asyncio.shield(close_task)
