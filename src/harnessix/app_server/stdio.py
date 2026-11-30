"""App Server的stdio传输：从stdin逐行读入请求帧，把Response逐帧写到stdout。

同步的读与写各由一个守护线程承担，事件循环只经有界队列与它们交接：读一帧交一帧，写队列有上限。
握手完成之前逐帧串行处理；之后每个请求在自己的任务里处理，同时处理的请求数受协商上限约束，
所以长轮询不会挡住审批、取消等请求。

本模块不负责：协议状态与方法分派（见`server`）、帧的内容；线程阻塞在底层读写上时不能被强行
中断，只保证它不妨碍进程退出。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from typing import BinaryIO

from harnessix.app_server.server import AgentProtocolServer, ConnectionState


class _StdioReader:
    """stdin的唯一读取者：守护线程逐行读入，经容量为1的队列交给事件循环。

    上一行被取走之后才读下一行。读到EOF（空字节串）或读取出错后线程结束。必须在事件循环里创建。

    Args:
        stream: 二进制输入流。
        max_message_bytes: 单帧字节上限；一次最多读入比它多1个字节，供下游判定超长。
    """

    def __init__(self, stream: BinaryIO, max_message_bytes: int) -> None:
        """创建读取队列并启动守护读取线程。

        Args:
            stream: 二进制输入流（通常是stdin）。
            max_message_bytes: 单帧字节上限，取构造时服务端的值；一次最多读入比它多1个字节，
                供下游判定超长。
        """
        self._stream = stream
        self._max_message_bytes = max_message_bytes
        self._loop = asyncio.get_running_loop()
        self._inbox: asyncio.Queue[bytes | BaseException] = asyncio.Queue(maxsize=1)
        self._stopped = threading.Event()
        self._future_lock = threading.Lock()
        self._put_future: concurrent.futures.Future[None] | None = None
        self._thread = threading.Thread(
            target=self._run,
            name="harnessix-stdio-reader",
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        """读取线程的主体：读一行，交给事件循环并等它被取走，再读下一行。

        读到EOF或读取出错时把结果交出后结束；被`stop()`、或事件循环已经关闭时直接结束。
        """
        while not self._stopped.is_set():
            try:
                item: bytes | BaseException = self._stream.readline(self._max_message_bytes + 1)
            except BaseException as error:
                item = error
            if self._stopped.is_set():
                return
            try:
                future = asyncio.run_coroutine_threadsafe(self._inbox.put(item), self._loop)
            except RuntimeError:
                return
            with self._future_lock:
                self._put_future = future
            try:
                future.result()
            except (concurrent.futures.CancelledError, RuntimeError):
                return
            finally:
                with self._future_lock:
                    if self._put_future is future:
                        self._put_future = None
            if isinstance(item, BaseException) or not item:
                return

    async def readline(self) -> bytes:
        """取下一行；读取线程在交付之前一直阻塞在容量为1的队列上。

        Returns:
            读到的一行（含行尾换行，最多`max_message_bytes + 1`字节）；EOF时返回空字节串。

        Raises:
            BaseException: 读取线程读取时遇到的异常，原样重新抛出。
        """
        item = await self._inbox.get()
        if isinstance(item, BaseException):
            raise item
        return item

    def stop(self) -> None:
        """让读取线程不再交付新行；已经阻塞在底层读取上的线程要等那次读取返回才会结束。"""
        self._stopped.set()
        with self._future_lock:
            if self._put_future is not None:
                self._put_future.cancel()


class _StdioWriter:
    """stdout的唯一写入者：守护线程按入队顺序逐帧写出并刷新，帧不会交错。

    写出是同步的，可能长时间阻塞；事件循环一侧的入队与关闭都有时限，不会被它拖住。
    线程结束（正常或出错）后不再接受新帧。必须在事件循环里创建。

    Args:
        stream: 二进制输出流。
        max_outbound_messages: 队列的物理容量。

    Attributes:
        failure: 写入线程遇到的异常；正常结束或尚未结束时为`None`。
    """

    def __init__(self, stream: BinaryIO, max_outbound_messages: int) -> None:
        """创建写队列并启动守护写入线程。

        Args:
            stream: 二进制输出流（通常是stdout）。
            max_outbound_messages: 队列的物理容量，取构造时服务端的值；
                握手后`enqueue`按协商的生效值限制排队。
        """
        self._stream = stream
        self._loop = asyncio.get_running_loop()
        self._outbox: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=max_outbound_messages)
        self._space = asyncio.Event()
        self._done = asyncio.Event()
        self._stopped = threading.Event()
        self._future_lock = threading.Lock()
        self._take_future: concurrent.futures.Future[bytes | None] | None = None
        self.failure: BaseException | None = None
        self._thread = threading.Thread(
            target=self._run,
            name="harnessix-stdio-writer",
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        """写入线程的主体：向事件循环取一帧，写出并刷新，再取下一帧。

        取到结束哨兵、被`stop()`、写出出错或事件循环已经关闭时结束；结束时把结果（含遇到的异常）
        报告给事件循环，等待者据此得知不会再有帧被写出。
        """
        failure: BaseException | None = None
        try:
            while not self._stopped.is_set():
                try:
                    future = asyncio.run_coroutine_threadsafe(self._outbox.get(), self._loop)
                except RuntimeError:
                    return
                with self._future_lock:
                    self._take_future = future
                try:
                    frame = future.result()
                except (concurrent.futures.CancelledError, RuntimeError):
                    return
                finally:
                    with self._future_lock:
                        if self._take_future is future:
                            self._take_future = None
                self._loop.call_soon_threadsafe(self._space.set)
                if frame is None:
                    break
                self._stream.write(frame)
                self._stream.flush()
        except BaseException as error:
            failure = error
        finally:
            try:
                self._loop.call_soon_threadsafe(self._finish, failure)
            except RuntimeError:
                pass

    def _finish(self, failure: BaseException | None) -> None:
        """在事件循环里记录写入线程的结束：保存遇到的异常，唤醒等待空位与等待结束的协程。

        Args:
            failure: 写入线程遇到的异常；正常结束时为`None`。
        """
        self.failure = failure
        self._space.set()
        self._done.set()

    async def enqueue(self, frame: bytes | None, *, limit: int, timeout_seconds: float) -> None:
        """把一帧排入写队列；`None`是让写入线程结束的哨兵。

        写入线程此前出过错时，原样抛出它遇到的异常。

        Args:
            frame: 待写出的帧，或`None`。
            limit: 队列里允许的最大帧数（协商的出站上限）；达到时等待。
            timeout_seconds: 最长等待时间。

        Raises:
            TimeoutError: 到时仍没有空位。
            BrokenPipeError: 写入线程已经正常结束。
        """
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            if self._done.is_set():
                if self.failure is not None:
                    raise self.failure
                raise BrokenPipeError("stdio Writer已经关闭")
            self._space.clear()
            if self._outbox.qsize() < limit:
                try:
                    self._outbox.put_nowait(frame)
                except asyncio.QueueFull:
                    pass
                else:
                    return
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("stdio出站队列等待超时")
            async with asyncio.timeout(remaining):
                await self._space.wait()

    async def close(self, *, limit: int, timeout_seconds: float) -> bool:
        """排入结束哨兵并等写入线程把已有的帧写完。

        Args:
            limit: 排入哨兵时使用的队列上限（协商的出站上限）。
            timeout_seconds: 排入哨兵与等待写完各自的最长时间，单位秒。

        Returns:
            线程已经结束或在时限内结束时为`True`；超时则让线程停止并返回`False`，
            队列里的帧可能没有写出。

        Raises:
            BaseException: 写入线程此前出过错时，`enqueue`原样抛出的那个异常。
            BrokenPipeError: 写入线程在排入哨兵之前已经正常结束（`enqueue`抛出）。
        """
        if self._done.is_set():
            return True
        try:
            await self.enqueue(None, limit=limit, timeout_seconds=timeout_seconds)
            async with asyncio.timeout(timeout_seconds):
                await self._done.wait()
        except TimeoutError:
            self.stop()
            return False
        return True

    async def wait_done(self) -> None:
        """等到写入线程结束（正常结束或出错）。"""
        await self._done.wait()

    def stop(self) -> None:
        """让写入线程不再取新帧；已经阻塞在底层写入上的线程要等那次写入返回才会结束。"""
        self._stopped.set()
        with self._future_lock:
            if self._take_future is not None:
                self._take_future.cancel()


async def _read_until_stopping(
    reader: _StdioReader,
    writer: _StdioWriter,
    stopping: asyncio.Event,
) -> bytes | None:
    """等下一行输入，同时观察写入线程结束与停止信号；三者谁先完成就按谁返回，
    其余两个等待任务被取消并收尾。

    Args:
        reader: stdin读取者。
        writer: stdout写入者；它的线程结束说明输出已不可用，不再读入新请求。
        stopping: 连接停止信号（出站超时或请求任务异常时置位）。

    Returns:
        读到的一行（EOF时为空字节串）；写入线程已结束或收到停止信号时为`None`，不再等待输入。

    Raises:
        BaseException: 读取线程遇到的异常（见`_StdioReader.readline`）。
    """
    read_task = asyncio.create_task(reader.readline(), name="harnessix-stdio-read")
    writer_task = asyncio.create_task(writer.wait_done(), name="harnessix-stdio-writer-done")
    stop_task = asyncio.create_task(stopping.wait(), name="harnessix-stdio-stop")
    tasks = (read_task, writer_task, stop_task)
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if writer_task in done or stop_task in done:
            return None
        return await read_task
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_stdio(
    server: AgentProtocolServer,
    input_stream: BinaryIO,
    output_stream: BinaryIO,
    *,
    outbound_timeout_seconds: float = 5.0,
) -> None:
    """在一对二进制流上运行一个客户端连接，直到输入结束或传输失败。

    结束时依次：停止读取、关闭`server`（连同应用服务）、等未完成的请求处理完、把队列里的
    Response写完。输入EOF是正常结束；写入线程出过错时，在关闭完成后原样抛出它遇到的I/O异常。

    Args:
        server: 尚未握手的协议服务端；本函数负责关闭它。
        input_stream: 读入请求帧的二进制流，每帧一行。
        output_stream: 写出Response的二进制流。
        outbound_timeout_seconds: 一帧等待写队列空位、以及结束时排空队列的最长时间。

    Raises:
        ValueError: `outbound_timeout_seconds`不是正数。
        TimeoutError: 出站写入没有在时限内完成（例如客户端不再读取stdout）。
    """

    if outbound_timeout_seconds <= 0:
        raise ValueError("stdio出站超时必须大于零")
    # 读写线程按握手前的服务端上限建立；`slots`是握手完成后按生效值建立的并发名额，
    # `pending`是进行中的请求任务，`outbound_timed_out`记录是否发生过出站超时。
    reader = _StdioReader(input_stream, server.limits.max_message_bytes)
    writer = _StdioWriter(output_stream, server.limits.max_outbound_messages)
    stopping = asyncio.Event()
    slots: asyncio.Semaphore | None = None
    pending: set[asyncio.Task[None]] = set()
    outbound_timed_out = False

    async def send_all(responses: tuple[bytes, ...]) -> None:
        """把Response依次排入写队列。

        某一帧在`outbound_timeout_seconds`秒内等不到队列空位时，记下出站超时并通知连接停止，
        这一批里其余的Response不再排队；超时在关闭完成后以`TimeoutError`报告。
        """
        nonlocal outbound_timed_out
        for response in responses:
            try:
                await writer.enqueue(
                    response,
                    limit=server.limits.max_outbound_messages,
                    timeout_seconds=outbound_timeout_seconds,
                )
            except TimeoutError:
                outbound_timed_out = True
                stopping.set()
                return

    async def dispatch(frame: bytes, limiter: asyncio.Semaphore) -> None:
        """在独立任务里处理一个请求并发出Response；无论结局如何都归还并发名额。"""
        try:
            await send_all(await server.process_frame(frame))
        finally:
            limiter.release()

    def settled(task: asyncio.Task[None]) -> None:
        """请求任务结束时的回调：移出待完成集合；任务以异常结束时通知连接停止。"""
        pending.discard(task)
        if not task.cancelled() and task.exception() is not None:
            stopping.set()

    try:
        # 读取循环：EOF（空字节串）、写入线程结束或停止信号都让循环结束，转入关闭。
        while line := await _read_until_stopping(reader, writer, stopping):
            if server.state is not ConnectionState.READY:
                # 握手完成之前逐帧串行处理：确认通知只有在`initialize`的结果提交之后处理才会
                # 生效（见`AgentProtocolServer._notification`）。
                await send_all(await server.process_frame(line))
                continue
            if slots is None:
                # READY后协商值冻结，避免在握手前捕获默认上限。
                slots = asyncio.Semaphore(server.limits.max_pending_requests)
            # 名额用完时在这里等待，读取循环随之暂停，同时处理的请求数不超过协商上限。
            await slots.acquire()
            task = asyncio.create_task(dispatch(line, slots), name="harnessix-stdio-request")
            pending.add(task)
            task.add_done_callback(settled)
    finally:
        # 关闭：先置位停止信号，再按`_shut_down`的顺序关闭；写入线程的错误优先于出站超时报告。
        stopping.set()
        if not await _shut_down(server, reader, writer, pending, outbound_timeout_seconds):
            outbound_timed_out = True
    if writer.failure is not None:
        raise writer.failure
    if outbound_timed_out:
        raise TimeoutError("stdio出站写入未在期限内完成")


async def _shut_down(
    server: AgentProtocolServer,
    reader: _StdioReader,
    writer: _StdioWriter,
    pending: set[asyncio.Task[None]],
    outbound_timeout_seconds: float,
) -> bool:
    """按顺序关闭连接，返回写队列是否在时限内排空。

    关闭顺序：停止读取 → 关闭`server`（连同应用服务，等待或取消后台Turn）→ 等待进行中的请求任务结束
    （它们的异常被收下）→ 排入结束哨兵并等写入线程写完已有的帧 → 停止写入线程。
    写队列在`outbound_timeout_seconds`秒内排不空时返回`False`，队列里剩下的帧可能没有写出。

    Args:
        server: 本连接的协议服务端。
        reader: stdin读取者。
        writer: stdout写入者。
        pending: 进行中的请求任务。
        outbound_timeout_seconds: 排空写队列的最长时间，单位秒。

    Returns:
        写入线程在时限内结束时为`True`，否则为`False`。

    Raises:
        BaseException: 写入线程此前出过错时，排入哨兵抛出的那个异常。
        BrokenPipeError: 写入线程在排入哨兵之前已经正常结束。
    """
    reader.stop()
    await server.close()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    closed = await writer.close(
        limit=server.limits.max_outbound_messages,
        timeout_seconds=outbound_timeout_seconds,
    )
    writer.stop()
    return closed
