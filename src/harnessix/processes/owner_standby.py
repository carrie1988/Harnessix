"""待命的POSIX Process Owner（ADR 0168 D6）：提前完成解释器启动与导入，下一条命令把Start帧交给它。

职责：启动Owner进程；至多保有一个尚未收到Start帧的待命Owner及其控制管道写端；把Start帧交给待命Owner，
没有可用的待命Owner时现场启动一个。
非职责：不持有Lease，不决定命令能否执行，也不带任何一条命令的配置：argv、cwd、环境、凭据、沙箱前缀、
期限与输出保护都只在Start帧里。待命Owner读到完整的Start帧之前不创建目标进程，所以“Lease、运行目录、
Start帧、目标”的顺序不变，提前的只是Owner进程本身。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import weakref
from collections.abc import Callable, Iterable
from concurrent.futures import Future, wait
from dataclasses import dataclass
from pathlib import Path

# Owner进程自身的环境：固定的系统`PATH`与`C`语言环境，使Owner的行为不受宿主环境影响。
# 目标进程的环境只来自Start帧，不继承这里的值。
_OWNER_ENVIRONMENT = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}


@dataclass(frozen=True, slots=True)
class OwnerLaunch:
    """一个Owner进程和只属于Supervisor的控制管道写端。

    由`spawn_standby_owner`或`_start_on_the_spot`创建，交给`SupervisedProcess`持有；
    控制管道写端由最终持有者负责关闭。

    Attributes:
        owner: Owner子进程，用于检查它是否已退出并回收它。
        control_fd: 控制管道写端的文件描述符；Owner持有读端。
    """

    owner: subprocess.Popen[bytes]
    control_fd: int


@dataclass(frozen=True, slots=True)
class _Standby:
    """待命Owner及其启动前测得的Owner实现摘要。

    Attributes:
        launch: 已启动、尚未收到Start帧的Owner及其控制管道写端。
        implementation: 启动Owner之前测得的Owner能力摘要；交接时必须等于Supervisor冻结能力的
            摘要，否则说明Owner源码或解释器在两次探测之间变了。
    """

    launch: OwnerLaunch
    implementation: str


def spawn_posix_owner(state_root: Path, read_fd: int, *location: str) -> subprocess.Popen[bytes]:
    """启动一个POSIX Owner；location是`--run-directory`或`--runs-directory`加对应的目录。

    Owner在自己的会话里运行，工作目录是状态根，标准输入输出都接到空设备；除控制管道读端
    `read_fd`外不继承任何描述符。调用方仍须自行关闭它手里的`read_fd`。

    Args:
        state_root: Supervisor的状态根目录，作为Owner的工作目录。
        read_fd: 控制管道读端，以`--control-fd`传给Owner并经`pass_fds`继承。
        *location: 两个字符串：`--run-directory <本次Run目录>`（现场启动，目录已确定），或
            `--runs-directory <runs目录>`（待命Owner，读到Start帧后按Process ID定位Run目录）。

    Returns:
        新启动的Owner子进程。

    Raises:
        OSError: 解释器无法启动。
    """
    return subprocess.Popen(
        (
            sys.executable,
            "-m",
            "harnessix.processes.posix_owner",
            "--control-fd",
            str(read_fd),
            *location,
        ),
        cwd=state_root,
        env=_OWNER_ENVIRONMENT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        pass_fds=(read_fd,),
        start_new_session=True,
    )


def spawn_standby_owner(state_root: Path, runs: Path) -> OwnerLaunch:
    """创建控制管道并启动一个等待Start帧的Owner；它的运行目录由Start帧里的Process ID决定。

    在`OwnerStandby`的后台线程里调用。无论启动成败，本进程手里的读端都在`finally`里关闭；
    启动失败（任何异常，包括`BaseException`）时写端也关闭，再原样抛出。

    Args:
        state_root: Supervisor的状态根目录。
        runs: 各次运行目录的父目录`<state_root>/runs`。

    Returns:
        待命Owner及控制管道写端。

    Raises:
        OSError: 管道创建失败或解释器无法启动。
    """
    read_fd, write_fd = os.pipe()
    try:
        owner = spawn_posix_owner(state_root, read_fd, "--runs-directory", str(runs))
    except BaseException:
        os.close(write_fd)
        raise
    finally:
        os.close(read_fd)
    return OwnerLaunch(owner, write_fd)


def _discard(launch: OwnerLaunch) -> None:
    """待命Owner没有目标进程，可以直接终止：关闭控制写端，杀死并回收它。

    阻塞到Owner被回收，异步调用方放到线程里执行。

    Args:
        launch: 要丢弃的待命Owner；关闭写端时的`OSError`被忽略。
    """
    try:
        os.close(launch.control_fd)
    except OSError:
        pass
    launch.owner.kill()
    launch.owner.wait()


def _prepared(pending: Future[_Standby]) -> _Standby | None:
    """返回一个已完成的future里启动成功的待命Owner；启动被取消或失败时返回None。

    Args:
        pending: 已完成（成功、失败或取消）的启动future；未完成时`exception()`会阻塞。

    Returns:
        启动成功时是待命Owner；future被取消或以异常结束时是`None`。
    """
    if pending.cancelled() or pending.exception() is not None:
        return None
    return pending.result()


def _discard_prepared(pending: Future[_Standby]) -> None:
    """future里启动成功的待命Owner被直接终止并回收；启动失败或被取消时什么都不做。

    用作future的完成回调：等待被取消后，后台线程启动完成的Owner不能再交给别的命令。

    Args:
        pending: 已完成的启动future。
    """
    standby = _prepared(pending)
    if standby is not None:
        _discard(standby.launch)


def _discard_all(pending: Iterable[Future[_Standby]]) -> None:
    """阻塞到全部启动future完成，再丢弃其中启动成功的待命Owner；在线程里调用。

    Args:
        pending: `OwnerStandby`尚未交出的启动future。
    """
    for future in wait(tuple(pending)).done:
        _discard_prepared(future)


def _release_control(pending: Future[_Standby]) -> None:
    """只关闭启动成功的待命Owner的控制写端，不杀它：Owner读到EOF后自行退出。

    用作future的完成回调，由`_abandon`登记；关闭时的`OSError`被忽略。

    Args:
        pending: 已完成的启动future。
    """
    standby = _prepared(pending)
    if standby is not None:
        try:
            os.close(standby.launch.control_fd)
        except OSError:
            pass


def _abandon(pending: list[Future[_Standby]]) -> None:
    """持有者未经aclose就被回收：关闭控制写端，待命Owner读到EOF后自行退出。

    由`weakref.finalize`在`OwnerStandby`被垃圾回收或解释器退出时调用；不阻塞，仍在启动中的
    future在完成时才执行回调。

    Args:
        pending: `OwnerStandby`的启动future列表（与实例共享同一个列表对象）。
    """
    for future in pending:
        future.add_done_callback(_release_control)


def _run_spawn(
    spawn: Callable[[], OwnerLaunch],
    implementation: Callable[[], str],
    pending: Future[_Standby],
) -> None:
    """后台线程主体：先测Owner实现摘要，再启动Owner，把结果或异常写进future。

    Args:
        spawn: 启动待命Owner的函数（`spawn_standby_owner`绑定状态根与`runs`目录）。
        implementation: 返回当前Owner能力摘要的函数；摘要先于Owner启动测量。
        pending: 接收结果的future；已被取消时直接返回，不启动Owner。
    """
    if not pending.set_running_or_notify_cancel():
        return
    try:
        digest = implementation()
        pending.set_result(_Standby(spawn(), digest))
    except BaseException as error:
        pending.set_exception(error)


class OwnerStandby:
    """至多一个待命Owner；任何一次不可用之后，本实例不再准备，余下的命令都现场启动。

    spawn在后台线程里启动Owner并返回它与控制写端；implementation给出启动前的Owner实现摘要，
    交接时与Supervisor冻结的能力摘要不同的待命Owner被丢弃。

    由开启`standby_owner`的`PosixProcessSupervisor`创建并持有，只在该Supervisor的事件循环里
    使用；`prepare`、`take`、`retire`、`aclose`都不加锁，依赖单事件循环的协作式调度。
    """

    def __init__(self, spawn: Callable[[], OwnerLaunch], implementation: Callable[[], str]) -> None:
        """记下启动函数与摘要函数；不立即启动Owner（第一次`prepare`才启动）。

        Args:
            spawn: 在后台线程里启动一个待命Owner的函数。
            implementation: 返回当前Owner能力摘要的函数，在后台线程里调用。
        """
        self._spawn = spawn
        self._implementation = implementation
        # 启动中或已启动、尚未交出的待命Owner，至多一个元素。
        self._pending: list[Future[_Standby]] = []
        # 为真后不再准备新的待命Owner。
        self._retired = False
        # 实例未经`aclose`就被回收时，关闭待命Owner的控制写端让它自行退出。
        weakref.finalize(self, _abandon, self._pending)

    @property
    def retired(self) -> bool:
        """已关闭，或者某个待命Owner不可用过；此后prepare不再启动新的待命Owner。"""
        return self._retired

    def prepare(self) -> None:
        """没有待命Owner时在后台启动一个；不等它完成，也不占用事件循环。

        已退役或已有一个待命Owner（启动中或已启动）时什么都不做。后台线程是守护线程。
        """
        if self._retired or self._pending:
            return
        pending: Future[_Standby] = Future()
        self._pending.append(pending)
        threading.Thread(
            target=_run_spawn,
            args=(self._spawn, self._implementation, pending),
            name="harnessix-owner-standby",
            daemon=True,
        ).start()

    async def take(self, implementation: str) -> OwnerLaunch | None:
        """交出待命Owner；没有、启动失败、已经退出或实现摘要不符时返回None，由调用方现场启动。

        流程：
        1. 没有待命Owner时返回`None`；
        2. 先从列表取走future，再等待后台启动完成；
        3. 启动以异常结束时本实例退役，返回`None`；
        4. 摘要不符或Owner已退出时回收它、本实例退役，返回`None`；否则交出它。

        取消：第2步等待时被取消，取走的future登记`_discard_prepared`回调，启动完成后即被回收，
        不会交给别的命令；`CancelledError`原样抛出。

        Args:
            implementation: Supervisor冻结的Owner能力摘要。

        Returns:
            可交接的待命Owner；为`None`时调用方应现场启动Owner。
        """
        if not self._pending:
            return None
        # 先取走再等待：并发的两次启动不会拿到同一个Owner。
        pending = self._pending.pop()
        try:
            standby = await asyncio.wrap_future(pending)
        except asyncio.CancelledError:
            # 被取消的只是这次等待；这个待命Owner不再交给别的命令，启动完成后即回收。
            pending.add_done_callback(_discard_prepared)
            raise
        except Exception:
            self._retired = True
            return None
        if standby.implementation != implementation or standby.launch.owner.poll() is not None:
            await self.retire(standby.launch)
            return None
        return standby.launch

    async def retire(self, launch: OwnerLaunch) -> None:
        """回收一个交接前就不可用的待命Owner，本实例此后不再准备新的。

        Args:
            launch: 要回收的待命Owner；在线程里关闭写端、杀死并回收它。
        """
        self._retired = True
        await asyncio.to_thread(_discard, launch)

    async def aclose(self) -> None:
        """终止并回收尚未交出的待命Owner；正在启动的先等它启动完。"""
        self._retired = True
        pending = tuple(self._pending)
        self._pending.clear()
        if pending:
            await asyncio.to_thread(_discard_all, pending)


async def _hand_over(
    standby: OwnerStandby,
    launch: OwnerLaunch,
    write: Callable[[int, bytes], None],
    body: bytes,
) -> bool:
    """把Start帧写给待命Owner；它在交接前已退出（管道断开）时回收它并返回False。

    Args:
        standby: 待命Owner的持有者；交接失败时由它回收Owner并退役。
        launch: `standby.take`交出的待命Owner。
        write: 把整帧写入描述符的阻塞函数，在线程里调用。
        body: 完整的Start帧，以换行结尾。

    Returns:
        写入成功时为真；管道断开时为假，调用方应改为现场启动。

    Raises:
        Exception: 管道断开以外的写入异常，回收Owner后原样抛出；调用方按启动失败处理，
            不重放。
    """
    try:
        await asyncio.to_thread(write, launch.control_fd, body)
    except BrokenPipeError:
        # 帧没有写完：待命Owner读不到以换行结尾的完整Start帧，目标一定没有启动，
        # 所以改为现场启动不构成重放。
        await standby.retire(launch)
        return False
    except Exception:
        await standby.retire(launch)
        raise
    return True


async def _start_on_the_spot(
    spawn: Callable[[int], subprocess.Popen[bytes]],
    write: Callable[[int, bytes], None],
    body: bytes,
) -> OwnerLaunch:
    """创建控制管道、现场启动一个Owner并写入Start帧。

    普通异常时杀掉并回收已启动的Owner、关闭管道两端，再原样抛出；成功时读端已关闭，写端随
    返回值交给调用方。

    取消：`CancelledError`不是`Exception`，等待启动或写入时被取消不做清理，因为线程里的启动
    或写入可能仍在进行；此时管道描述符与已启动的Owner都不由本函数回收。

    Args:
        spawn: 以控制管道读端启动Owner的函数，在线程里调用。
        write: 把整帧写入描述符的阻塞函数，在线程里调用。
        body: 完整的Start帧，以换行结尾。

    Returns:
        新Owner及控制管道写端。

    Raises:
        Exception: 管道创建、Owner启动或写入的异常，清理后原样抛出。
    """
    # -1 表示该端还没打开或已经关闭；`owner`为`None`表示还没启动Owner。
    read_fd = write_fd = -1
    owner: subprocess.Popen[bytes] | None = None
    try:
        read_fd, write_fd = os.pipe()
        owner = await asyncio.to_thread(spawn, read_fd)
        os.close(read_fd)
        read_fd = -1
        await asyncio.to_thread(write, write_fd, body)
    except Exception:
        if owner is not None:
            owner.kill()
            await asyncio.to_thread(owner.wait)
        for descriptor in (read_fd, write_fd):
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
        raise
    return OwnerLaunch(owner, write_fd)


async def deliver_owner_start(
    standby: OwnerStandby | None,
    implementation: str,
    spawn: Callable[[int], subprocess.Popen[bytes]],
    write: Callable[[int, bytes], None],
    body: bytes,
) -> OwnerLaunch:
    """把Start帧交给一个Owner并返回它：优先用待命Owner，没有可用的时用spawn现场启动。

    普通异常时已终止并回收本次用到的Owner、关闭本次的管道，再原样抛出。等待被取消不能证明后台
    的启动或写入已经结束，这时不做回收，由调用方按原规则保留Lease状态。

    流程：
    1. 有待命Owner且`take`交出了它时，写入Start帧；写入成功即返回它；
    2. 其余情况（没有待命Owner、不可用、管道断开）现场启动一个Owner并写入Start帧。

    Args:
        standby: 待命Owner的持有者；为`None`时（Windows或未开启待命）总是现场启动。
        implementation: Supervisor冻结的Owner能力摘要，交接时与待命Owner的摘要比较。
        spawn: 以控制管道读端现场启动Owner的函数。
        write: 把整帧写入描述符的阻塞函数，在线程里调用。
        body: 完整的Start帧，以换行结尾。

    Returns:
        已收到Start帧的Owner及控制管道写端。

    Raises:
        Exception: 交接或现场启动的异常，见`_hand_over`与`_start_on_the_spot`。
    """
    if standby is not None:
        launch = await standby.take(implementation)
        if launch is not None and await _hand_over(standby, launch, write, body):
            return launch
    return await _start_on_the_spot(spawn, write, body)
