"""POSIX工作区的只读访问能力：逻辑路径校验、敏感路径拒绝与逐段无链接跟随的打开。

内容：
- `WorkspaceReadPolicy`/`PatchTargetPolicy`：跨平台共用的相对路径语法与敏感名称拒绝规则；
- `Workspace`：持有工作区根目录，从根逐段以`O_NOFOLLOW`打开目标，读取前后核对每一段的身份，
  读取期间有任何一段被替换都报`workspace_changed`；
- `ReadOperation`与`run_read_operation`：一次读取的取消标志、时限和线程执行。

失败一律以`ReadToolError`的错误码表达（`path_denied`、`wrong_file_type`、`workspace_changed`、
`timeout`），`PermissionError`与`FileNotFoundError`原样上抛，由调用方映射为错误码。

本模块不负责：Tool注册与结果序列化（见`tools.read_catalog`、`tools.runtime`）、Windows上的读取
（见`tools.windows_read_port`）、文件内容的解码与分页（见`tools.files`）。它也不是OS Sandbox：
只约束经由它打开的路径，不限制同一进程的其他文件访问。
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event
from types import TracebackType
from typing import TYPE_CHECKING, Self

from harnessix.domain.cancellation import TurnCancelled
from harnessix.domain.digests import digest
from harnessix.tools.contracts import READ_TIMEOUT_SECONDS, ReadToolError

if TYPE_CHECKING:
    from harnessix.workspace.windows_directory_cache import DirectoryHandles

# 任一路径段（不区分大小写）等于这些名称即拒绝：版本库与本程序状态目录、凭据目录和私钥文件。
# 另有“.env.”前缀的段在`WorkspaceReadPolicy.parts`里一并拒绝。
_DENIED_NAMES = frozenset(
    {
        ".git",
        ".harnessix",
        ".codex",
        ".ssh",
        ".aws",
        ".gnupg",
        ".env",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
    }
)
# 密钥与证书文件的后缀：读取策略拒绝，补丁目标策略放开（见`PatchTargetPolicy`）。
_DENIED_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
# 路径里的控制字符（码位 0～31 与 127）。整仓搜索每个条目都要检查，所以用预编译正则；
# 逐字符的生成器在Dify检出上约占0.3秒。
_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f]")


def identity(info: os.stat_result) -> tuple[int, int]:
    """文件系统对象的身份`(st_dev, st_ino)`；按名字看到的与已打开的描述符身份不同即说明被替换。

    Args:
        info: `stat`、`lstat` 或 `fstat` 的结果。

    Returns:
        `(设备号, inode 号)`。
    """
    return info.st_dev, info.st_ino


def revision_state(info: os.stat_result) -> tuple[int, ...]:
    """对象的修订状态：身份加类型权限、链接数、大小和修改/变更时间（纳秒）。

    读取前后的修订状态不同即视为内容在读取期间变化；读工具的`revision`也由它参与计算。

    Args:
        info: 对象的 `stat` 结果。

    Returns:
        `(设备号, inode 号, st_mode, 链接数, 大小（字节）, mtime 纳秒, ctime 纳秒)`。
    """
    return (
        *identity(info),
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


class ReadOperation:
    """一次有界读取的执行状态：取消标志、单调时钟截止时间，以及本次操作内复用的根与目录句柄。

    由`run_read_operation`创建并交给工作线程；`stopped`由事件循环一侧设置、工作线程读取
    （`threading.Event`跨线程安全），其余字段只由工作线程使用。读取代码在每个步骤之间调用
    `checkpoint()`，取消与超时都在那里生效；它不会打断正在进行的单个系统调用。
    """

    def __init__(self, *, timeout_seconds: int | float = READ_TIMEOUT_SECONDS) -> None:
        """从现在起计时`timeout_seconds`秒。

        Args:
            timeout_seconds: 本次读取的时限，单位秒，有限正数；默认 5 秒。

        Raises:
            ValueError: 时限不是有限正数（布尔值也拒绝）。
        """
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
            raise ValueError("读取操作时限必须是有限正数")
        float_timeout_seconds = float(timeout_seconds)
        if not math.isfinite(float_timeout_seconds) or float_timeout_seconds <= 0:
            raise ValueError("读取操作时限必须是有限正数")
        self.stopped = Event()
        self.deadline = time.monotonic() + float_timeout_seconds
        # Workspace.pinned_root在本次操作期间固定的根目录描述符；为None时每次打开都按路径核对根。
        self.pinned_root: int | None = None
        # Windows：本次操作内已核对的目录句柄（windows_read_port.directory_scope）；
        # 为None时每个文件都从根走完整的句柄链。
        self.windows_directories: DirectoryHandles | None = None

    def checkpoint(self) -> None:
        """检查取消与时限；两者都未发生时立即返回。

        Raises:
            TurnCancelled: 调用方已取消本次读取。
            ReadToolError: `timeout`，已到截止时间。
        """
        if self.stopped.is_set():
            raise TurnCancelled
        if time.monotonic() >= self.deadline:
            raise ReadToolError("timeout")


async def run_read_operation[T](
    reader: Callable[[ReadOperation], T],
    *,
    timeout_seconds: int | float = READ_TIMEOUT_SECONDS,
) -> T:
    """在线程中执行受限读取；调用方取消时先通知并回收线程。

    线程无法被强制终止，所以取消时先设置`operation.stopped`，再一直等到工作线程在下一个
    `checkpoint()`退出；其间再次到来的取消被吸收，线程自身的异常被丢弃，最后重新抛出取消，
    保证返回时不会遗留仍在读取工作区的线程。

    Args:
        reader: 在工作线程中执行的读取函数，接收本次的`ReadOperation`。
        timeout_seconds: 本次读取的时限。

    Returns:
        `reader`的返回值。

    Raises:
        ReadToolError: `reader`抛出的读取错误（包括`timeout`）原样上抛。
        asyncio.CancelledError: 调用方取消；此时工作线程已经结束。
    """

    operation = ReadOperation(timeout_seconds=timeout_seconds)
    worker = asyncio.create_task(asyncio.to_thread(reader, operation))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        operation.stopped.set()
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        raise


def _parts(path: str, *, max_bytes: int = 1024, max_parts: int = 64) -> tuple[str, ...]:
    """按相对路径语法把`path`拆成路径段；只做语法检查，不访问文件系统。

    拒绝：空串、超过`max_bytes`个UTF-8字节、含反斜杠或控制字符、段数超过`max_parts`、
    任一段为空/“.”/“..”或超过255字节。绝对路径的首段为空，因此同样被拒绝。“.”表示根，返回空元组。

    Args:
        path: 待检查的相对路径，以“/”分隔。
        max_bytes: 整个路径的 UTF-8 字节上限，默认 1024。
        max_parts: 路径段数上限，默认 64。

    Returns:
        路径段元组；`path` 为“.”时为空元组。

    Raises:
        ReadToolError: `path_denied`，路径不符合上述语法。
    """
    try:
        encoded = path.encode("utf-8")
    except UnicodeError:
        raise ReadToolError("path_denied") from None
    if (
        not encoded
        or len(encoded) > max_bytes
        or "\\" in path
        or _CONTROL_CHARACTER.search(path) is not None
    ):
        raise ReadToolError("path_denied")
    if path == ".":
        return ()
    parts = tuple(path.split("/"))
    if len(parts) > max_parts or any(p in {"", ".", ".."} or len(p.encode()) > 255 for p in parts):
        raise ReadToolError("path_denied")
    return parts


def is_key_or_certificate_file(path: str) -> bool:
    """末段是否以.key、.pem、.p12或.pfx结尾（不区分大小写）。

    补丁可以写这类文件，但从不显示其内容（ADR 0172）。

    Args:
        path: 相对工作区根的路径，以“/”分隔。

    Returns:
        末段是密钥或证书文件时为 True，否则为 False。
    """
    return path.rsplit("/", 1)[-1].casefold().endswith(_DENIED_SUFFIXES)


class WorkspaceReadPolicy:
    """跨平台共享的逻辑路径与敏感名称拒绝策略。

    无状态、不访问文件系统，可以在线程间共享。比较一律不区分大小写（`casefold`），
    使大小写不敏感的文件系统上换个大小写也绕不过拒绝规则。
    """

    # 任一路径段（不区分大小写）以这些后缀结尾即拒绝；读取策略为密钥与证书后缀，子类可放开。
    denied_suffixes: tuple[str, ...] = _DENIED_SUFFIXES

    def __init__(
        self,
        denied_paths: tuple[str, ...] = (),
        *,
        path_max_bytes: int = 1024,
        path_max_parts: int = 64,
    ) -> None:
        """建立策略。

        Args:
            denied_paths: 宿主额外拒绝的相对路径前缀；按路径段整段匹配，覆盖其下全部内容。
            path_max_bytes: 单个路径的UTF-8字节上限。
            path_max_parts: 单个路径的段数上限。

        Raises:
            ReadToolError: `path_denied`，`denied_paths`中有不合相对路径语法的条目
                （按默认的字节与段数上限检查）。
        """
        self.denied_paths = tuple(sorted({_parts(path.casefold()) for path in denied_paths}))
        self.path_max_bytes = path_max_bytes
        self.path_max_parts = path_max_parts

    def parts(self, path: str) -> tuple[str, ...]:
        """校验一个相对路径并返回其路径段（保留原大小写）。

        依次检查路径语法、每一段是否为敏感名称、“.env.”前缀或拒绝后缀，以及是否落在
        `denied_paths`之下；只看名字，不判断文件是否存在。

        Args:
            path: 待检查的相对路径。

        Returns:
            路径段元组（保留原大小写）；“.”为空元组。

        Raises:
            ReadToolError: `path_denied`，语法不合法或命中任一拒绝规则；不区分具体原因。
        """
        parts = _parts(
            path,
            max_bytes=self.path_max_bytes,
            max_parts=self.path_max_parts,
        )
        folded = tuple(part.casefold() for part in parts)
        if any(
            part in _DENIED_NAMES or part.startswith(".env.") or part.endswith(self.denied_suffixes)
            for part in folded
        ) or any(folded[: len(prefix)] == prefix for prefix in self.denied_paths):
            raise ReadToolError("path_denied")
        return parts

    def scope_fields(self) -> dict[str, object]:
        """参与工作区`scope`摘要的策略字段；策略一变，`scope`与依赖它的Tool版本随之改变。

        Returns:
            新建的字典：宿主拒绝前缀、敏感名称（排序后）与拒绝后缀。
        """
        return {
            "denied_paths": self.denied_paths,
            "denied_names": sorted(_DENIED_NAMES),
            "denied_suffixes": self.denied_suffixes,
        }


class PatchTargetPolicy(WorkspaceReadPolicy):
    """内置补丁及其回滚的写目标：放开密钥与证书后缀，敏感名称与.env.*照旧拒绝（ADR 0172）。

    只由补丁与回滚的规划、发布和复核显式选用；读取工具与其余观察仍用默认策略。
    """

    # 补丁目标不按后缀拒绝：`.key`、`.pem`、`.p12`、`.pfx` 可以作为补丁目标。
    denied_suffixes = ()


def _open_path_component(
    stack: ExitStack,
    parent: int,
    part: str,
    *,
    expected_directory: bool,
    same_device: int | None,
) -> int:
    """在`parent`下打开路径的一段，确认打开的正是检查过的对象，返回它的描述符。

    安全边界：检查与打开之间名字可能被换掉（TOCTOU）。所以先按名字`lstat`并检查类型，再以
    `O_NOFOLLOW`打开（名字被换成符号链接时打开失败，不会跟随到工作区外），打开后再对描述符
    `fstat`检查类型，并要求前后两次的身份相同。`O_NONBLOCK`让名字被换成FIFO时打开也不会阻塞。
    新描述符先登记到`stack`再做打开后的检查，任何检查失败时它都会被关闭。

    Args:
        stack: 本次打开的描述符登记处；新描述符登记在其中，随它关闭。
        parent: 父目录的描述符。
        part: 要打开的一段名字。
        expected_directory: 这一段应为目录（中间段或目标是目录）时为 True，否则应为普通文件。
        same_device: 给出时这一段必须位于该设备号上；None 表示不检查。

    Returns:
        这一段的只读描述符，归 `stack` 所有。

    Raises:
        ReadToolError: `path_denied`（符号链接、硬链接，或`same_device`给出时跨越设备）、
            `wrong_file_type`（类型不符）、`workspace_changed`（打开失败或身份改变）。
        FileNotFoundError: 这一段不存在。
        PermissionError: 无权访问这一段。
    """
    before = os.stat(part, dir_fd=parent, follow_symlinks=False)
    Workspace._check_type(before, directory=expected_directory)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    if expected_directory:
        flags |= os.O_DIRECTORY
    try:
        fd = os.open(part, flags, dir_fd=parent)
    except PermissionError:
        raise
    except OSError:
        raise ReadToolError("workspace_changed") from None
    stack.callback(os.close, fd)
    after = os.fstat(fd)
    Workspace._check_type(after, directory=expected_directory)
    if same_device is not None and after.st_dev != same_device:
        raise ReadToolError("path_denied")
    if identity(before) != identity(after):
        raise ReadToolError("workspace_changed")
    return fd


def _verify_links_unchanged(links: list[tuple[int, str, int]], operation: ReadOperation) -> None:
    """复核打开过的每一段：父目录里的名字仍指向当时打开的那个对象。

    读取期间若有任一段被替换（例如目录被换成指向工作区外的符号链接），刚读到的内容就不能
    算作这个路径的内容。每一段之间检查一次取消与时限。

    Args:
        links: 打开过的每一段 `(父目录描述符, 段名, 该段的描述符)`，按从根到目标的顺序。
        operation: 本次读取的取消与时限。

    Raises:
        ReadToolError: `workspace_changed`，某一段的身份变了，或名字已无法`lstat`。
    """
    try:
        for parent, name, child in links:
            operation.checkpoint()
            if identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != identity(
                os.fstat(child)
            ):
                raise ReadToolError("workspace_changed")
    except OSError:
        raise ReadToolError("workspace_changed") from None


class Workspace:
    """宿主选择的本地目录能力；生命周期内保留根 FD，不等价于 OS Sandbox。

    根路径在构造时解析一次符号链接，此后每次访问都从“/”逐段以`O_NOFOLLOW`重开根并核对身份；
    持有根描述符期间该目录的inode不会被回收，身份相同即可确认仍是原目录。`scope`是这份能力的
    摘要（策略版本、根路径、根身份与拒绝规则），进入每个读结果的`revision`和Tool定义。

    多个读取线程可以同时调用`open`；`close`不与它们互斥，由调用方保证关闭时没有进行中的读取
    （`CodingToolRuntime.aclose`先占满全部并发名额再关闭）。
    """

    def __init__(
        self,
        root: Path,
        *,
        denied_paths: tuple[str, ...] = (),
        path_max_bytes: int = 1024,
        path_max_parts: int = 64,
        patch_targets: bool = False,  # 只由补丁与回滚传True（ADR 0172）
    ) -> None:
        """打开工作区根并固定它的身份。

        Args:
            root: 工作区根目录，必须已存在；其中的符号链接在这里解析一次。
            denied_paths: 额外拒绝的相对路径前缀，见`WorkspaceReadPolicy`。
            path_max_bytes: 单个路径的UTF-8字节上限。
            path_max_parts: 单个路径的段数上限。
            patch_targets: 为True时改用`PatchTargetPolicy`。

        Raises:
            ValueError: 当前平台不是具备`O_NOFOLLOW`的POSIX系统。
            OSError: 根目录不存在或无法打开。
        """
        if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
            raise ValueError("当前工作区实现仅支持具备 no-follow 的 POSIX 系统")
        self._policy = (PatchTargetPolicy if patch_targets else WorkspaceReadPolicy)(
            denied_paths,
            path_max_bytes=path_max_bytes,
            path_max_parts=path_max_parts,
        )
        self.root = root.resolve(strict=True)
        self._root_fd: int | None = self._open_root()
        info = os.fstat(self._root_fd)
        self._identity = identity(info)
        self.scope = digest(
            {
                "policy": "workspace-read/v1",
                "root": str(self.root),
                "identity": self._identity,
                **self._policy.scope_fields(),
            }
        )

    def _open_root(self) -> int:
        """从“/”逐段无链接跟随地打开根路径并返回新描述符；根路径上任一段变成符号链接即失败。

        Returns:
            根目录的新描述符，由调用方关闭。

        Raises:
            OSError: 某一段不存在、不是目录、是符号链接（`O_NOFOLLOW`）或无权访问；已打开的
                中间描述符在抛出前关闭。
        """
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open("/", flags)
        try:
            for part in self.root.parts[1:]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    def parts(self, path: str) -> tuple[str, ...]:
        """按本工作区的策略校验相对路径并返回路径段，见`WorkspaceReadPolicy.parts`。

        Args:
            path: 待检查的相对路径。

        Returns:
            路径段元组（保留原大小写）；“.”为空元组。

        Raises:
            ReadToolError: `path_denied`。
        """
        return self._policy.parts(path)

    def _current_root(self) -> int:
        """按路径重开根并确认仍是构造时的那个目录；返回的新描述符由调用方关闭。

        Returns:
            根目录的新描述符。

        Raises:
            ReadToolError: `workspace_changed`，工作区已关闭、根路径无法打开或已被替换。
        """
        if self._root_fd is None:
            raise ReadToolError("workspace_changed")
        try:
            fd = self._open_root()
        except OSError:
            raise ReadToolError("workspace_changed") from None
        if identity(os.fstat(fd)) != self._identity:
            os.close(fd)
            raise ReadToolError("workspace_changed")
        return fd

    @contextmanager
    def open(
        self,
        path: str,
        operation: ReadOperation,
        *,
        directory: bool,
        same_device: int | None = None,
    ) -> Iterator[int]:
        """从根逐段打开`path`，在`with`块内交出目标的只读描述符，退出时复核整条路径未被替换。

        每一段先按名字`lstat`、检查类型，再以`O_NOFOLLOW`打开并比对身份：符号链接与链接数
        不为1的普通文件（硬链接）一律拒绝，中间段必须是目录。打开带`O_NONBLOCK`，名字在检查与
        打开之间被换成FIFO时也不会阻塞。`with`块正常结束后依次复核：目标的修订状态未变、
        根仍是原目录、每一段的名字仍指向当时打开的对象。`with`块内抛出异常时跳过复核，
        描述符照样全部关闭。描述符归本方法所有，调用方不得关闭或在块外使用。

        Args:
            path: 相对工作区根的路径；“.”表示根本身。
            operation: 本次读取的取消与时限，每一段之间检查一次。
            directory: 目标应为目录（True）还是普通文件（False）。
            same_device: 给出时每一段都必须位于该设备上，不跨越挂载点。

        Yields:
            目标的只读描述符（目录或普通文件）。

        Raises:
            ReadToolError: `path_denied`（路径被策略拒绝、遇到链接或硬链接、跨越设备）、
                `wrong_file_type`（类型不符，包括特殊文件）、`workspace_changed`（打开时或
                读取期间路径被替换、目标内容变化）、`timeout`。
            TurnCancelled: 调用方取消。
            FileNotFoundError: 某一段不存在。
            PermissionError: 无权访问某一段。
        """
        # 1. 只按名字校验路径（不触碰文件系统），再检查取消与时限。
        parts = self.parts(path)
        operation.checkpoint()
        # 2. 从根出发逐段打开；全部描述符登记在 `stack` 上，任何退出路径都会关闭。
        with ExitStack() as stack:
            fd = _root(self, operation)
            stack.callback(os.close, fd)
            # 打开过的每一段：(父目录描述符, 段名, 该段的描述符)，退出时据此复核名字仍指向它。
            links: list[tuple[int, str, int]] = []
            for index, part in enumerate(parts):
                operation.checkpoint()
                parent = fd
                is_intermediate = index < len(parts) - 1
                fd = _open_path_component(
                    stack,
                    parent,
                    part,
                    expected_directory=is_intermediate or directory,
                    same_device=same_device,
                )
                links.append((parent, part, fd))
            # 3. 记下目标读取前的修订状态，交出描述符供调用方读取。
            before_read = os.fstat(fd)
            self._check_type(before_read, directory=directory)
            yield fd
            # 以下复核只在`with`块正常结束后执行：块内抛出的异常经`contextmanager`从`yield`处
            # 传入，越过复核，由`ExitStack`关闭全部描述符。
            operation.checkpoint()
            if revision_state(before_read) != revision_state(os.fstat(fd)):
                raise ReadToolError("workspace_changed")
            os.close(_root(self, operation))
            _verify_links_unchanged(links, operation)

    @staticmethod
    def _check_type(info: os.stat_result, *, directory: bool) -> None:
        """拒绝符号链接与硬链接（链接数不为1的普通文件），再要求对象是目录或普通文件。

        硬链接可以让工作区内的名字指向工作区外或被拒绝的文件，所以按`path_denied`处理；
        FIFO、设备等特殊文件按`wrong_file_type`处理。

        Args:
            info: 待检查对象的 `lstat` 或 `fstat` 结果。
            directory: 期望目录（True）还是普通文件（False）。

        Raises:
            ReadToolError: `path_denied`（符号链接或硬链接）、`wrong_file_type`（类型不符）。
        """
        if stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
            raise ReadToolError("path_denied")
        if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
            raise ReadToolError("wrong_file_type")

    def close(self) -> None:
        """释放根描述符；可重复调用。此后的任何打开都报`workspace_changed`。"""
        if self._root_fd is not None:
            os.close(self._root_fd)
            self._root_fd = None

    def __enter__(self) -> Self:
        """进入上下文，返回自身；根描述符已在构造时打开。"""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """退出上下文时释放根描述符，见 `close`；不吞掉上下文内的异常。"""
        self.close()


def _root(workspace: Workspace, operation: ReadOperation) -> int:
    """本次打开的起点：操作固定了根时用它的副本，否则按路径重新打开并核对根。

    Args:
        workspace: 本次读取所在的工作区。
        operation: 本次读取操作；`pinned_root` 不为 None 时表示根已固定。

    Returns:
        根目录的新描述符（复制或重开得到），由调用方关闭。

    Raises:
        ReadToolError: `workspace_changed`，未固定根且根已关闭、无法打开或已被替换。
    """
    pinned = getattr(operation, "pinned_root", None)
    return workspace._current_root() if pinned is None else os.dup(pinned)


@contextmanager
def pinned_root(workspace: Workspace, operation: ReadOperation) -> Iterator[None]:
    """一次读取操作只在开头与结尾按路径核对根，其间各次打开都从这个根出发（ADR 0160）。

    不固定时每打开一个文件，前后都要从“/”逐段重新打开并核对根，16000个文件的仓库5秒内搜不完。
    固定的描述符始终指向原来的根目录：其间根路径即使被替换，读取也不会落到别处，结束时的核对报
    workspace_changed。各路径段的no-follow与身份核对不变。固定只属于这一次操作，不在Workspace上共享。

    流程：
    1. 本次操作已固定根（嵌套调用）时直接执行，不重复固定；
    2. 按路径核对根并把描述符记在 `operation.pinned_root` 上；
    3. 执行读取；无论成功与否，结束时关闭固定的描述符并清除记录；
    4. 正常结束时再按路径核对一次根；执行过程抛出异常时不做这一步，原异常照常上抛。

    Args:
        workspace: 本次读取所在的工作区。
        operation: 本次读取操作，固定的根记在它上面。

    Yields:
        None；在 `with` 块内执行读取。

    Raises:
        ReadToolError: `workspace_changed`，开始或结束时根已被替换、无法打开或工作区已关闭。
    """
    if operation.pinned_root is not None:
        yield
        return
    operation.pinned_root = workspace._current_root()
    try:
        yield
    finally:
        os.close(operation.pinned_root)
        operation.pinned_root = None
    os.close(workspace._current_root())
