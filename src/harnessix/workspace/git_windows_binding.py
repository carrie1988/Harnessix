"""Windows Git只读绑定：固定原生根、可执行文件及其句柄身份。"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from harnessix.domain.digests import digest as canonical_digest
from harnessix.domain.errors import KernelError
from harnessix.workspace.windows import WindowsWorkspaceRoot


def validate_windows_git_executable(path: Path) -> Path:
    """校验Windows Git可执行文件的绑定：Doctor与执行端共用；不先解析掉Junction再校验。

    要求：在Windows上；路径是绝对路径、扩展名是`.exe`（不区分大小写）、不含控制字符；
    沿句柄链能打开，路径上没有Reparse Point，目标不是目录、不是Reparse Point，且只有一个硬链接。
    先解析Junction再校验会让一个经Junction指向别处的路径通过检查，因此直接按给出的路径逐段检查。

    Args:
        path: 配置里给出的Git可执行文件路径。

    Returns:
        原样返回`path`。

    Raises:
        KernelError: `product_git_platform_unsupported`，不在Windows上；`product_git_invalid`，
            路径不合规或句柄链检查失败。
    """
    if os.name != "nt":
        raise KernelError("product_git_platform_unsupported", "Windows Git需要原生宿主")
    if (
        not path.is_absolute()
        or path.suffix.casefold() != ".exe"
        or any(ord(value) < 32 or ord(value) == 127 for value in str(path))
    ):
        raise KernelError("product_git_invalid", "Git必须绑定绝对普通EXE文件")
    try:
        with _executable_handle(path):
            return path
    except (OSError, KernelError):
        raise KernelError("product_git_invalid", "Git原生可执行文件绑定无效") from None


@contextmanager
def _executable_handle(path: Path) -> Iterator[tuple[WindowsWorkspaceRoot, int]]:
    """固定EXE所在的目录并沿句柄链打开EXE，交出父根与EXE句柄，退出时全部关闭。

    EXE不能是目录或Reparse Point（属性位 0x410 是二者之和），也不能有多个硬链接。

    Args:
        path: EXE的绝对路径。

    Yields:
        （EXE所在目录的原生根，EXE的句柄）；两者在`with`块结束时关闭。

    Raises:
        KernelError: `workspace_binding_invalid`等父目录绑定失败的错误码；路径上有Reparse Point
            时的`workspace_path_denied`；`product_git_invalid`，EXE是目录、链接或多硬链接文件。
        OSError: EXE不存在或打不开。
    """
    with ExitStack() as resources:
        parent = WindowsWorkspaceRoot(path.parent)
        resources.callback(parent.close)
        # 与Workspace端口共用父链和叶句柄，不引入另一套CreateFile边界。
        handles, _ = parent._open_chain(path.name)  # noqa: SLF001
        resources.callback(parent._close_all, handles)  # noqa: SLF001
        info = parent._information(handles[-1])  # noqa: SLF001
        if info.attributes & 0x410 or info.links != 1:
            raise KernelError("product_git_invalid", "Git不能是目录、链接或多硬链接文件")
        yield parent, handles[-1]


@dataclass(frozen=True)
class WindowsGitBinding:
    """一次Git命令期间同时持有的Workspace根与EXE句柄，以及它们的指纹；并非隔离恶意同UID宿主。

    由`pin_windows_git`创建，命令结束时随上下文一起释放。持有句柄期间（不共享删除）EXE
    与根目录不能被改名、删除或替换；`verify`用来在命令前后确认二者没有变化。
    同一用户的其他进程仍可以在别处做别的事，因此这不是对恶意同UID进程的隔离。

    Attributes:
        root: 已固定的Workspace根。
        executable_parent: 已固定的EXE所在目录。
        executable_handle: EXE的句柄。
        fingerprint: 固定时计算的指纹，见`_fingerprint`。
    """

    root: WindowsWorkspaceRoot
    executable_parent: WindowsWorkspaceRoot
    executable_handle: int
    fingerprint: str

    def verify(self) -> None:
        """重新观察Workspace根并重算指纹；根或Git可执行文件自固定以来有变化时失败。

        Raises:
            KernelError: `process_binding_changed`，以及观察根失败的错误码。
        """
        self.root.observe(".", access="read")
        current = _fingerprint(self.root, self.executable_parent, self.executable_handle)
        if current != self.fingerprint:
            raise KernelError("process_binding_changed", "Git只读绑定在执行期间变化")


def _fingerprint(root: WindowsWorkspaceRoot, parent: WindowsWorkspaceRoot, handle: int) -> str:
    """计算绑定的指纹：Workspace根的路径与身份、EXE所在目录、EXE当前修订身份（含大小与写入时间）
    的摘要。

    Args:
        root: 已固定的Workspace根。
        parent: 已固定的EXE所在目录。
        handle: EXE的句柄。

    Returns:
        规范摘要，64 位小写十六进制。

    Raises:
        OSError: 读取EXE信息失败。
    """
    info = parent._information(handle)  # noqa: SLF001 - 同一原生句柄的前后身份
    return canonical_digest(
        {
            "workspace_path": os.path.normcase(str(root.path)),
            "workspace_identity": root.root_identity,
            "executable_parent": os.path.normcase(str(parent.path)),
            "executable_identity": parent._revision_identity(info),  # noqa: SLF001
        }
    )


@contextmanager
def pin_windows_git(root: Path, executable: Path) -> Iterator[WindowsGitBinding]:
    """固定Workspace根与Git EXE，完整持有句柄直至命令终结；关闭时只释放自己打开的句柄。

    流程：校验EXE路径；打开Workspace根；打开EXE所在目录与EXE句柄；计算指纹并交出绑定。
    任一步失败时已打开的句柄全部关闭。

    Args:
        root: Workspace根目录。
        executable: Git可执行文件的绝对路径。

    Yields:
        绑定对象；`with`块结束时关闭全部句柄。

    Raises:
        KernelError: 见`validate_windows_git_executable`与`WindowsWorkspaceRoot`的构造。
    """
    validate_windows_git_executable(executable)
    with ExitStack() as resources:
        workspace = WindowsWorkspaceRoot(root)
        resources.callback(workspace.close)
        parent, handle = resources.enter_context(_executable_handle(executable))
        yield WindowsGitBinding(workspace, parent, handle, _fingerprint(workspace, parent, handle))


@contextmanager
def pin_windows_git_state(path: Path) -> Iterator[None]:
    """在Git私有状态目录创建之前固定现有的原生父链；已有的Junction不能先被`resolve`隐藏。

    流程：从`path`向上找到第一个已存在的祖先，途中遇到符号链接或Junction、
    或到达盘符根仍不存在时拒绝；以该祖先为根打开原生根（路径上任何Reparse Point都会被拒绝），
    在`with`块期间保持打开。

    Args:
        path: 即将创建的状态目录。

    Yields:
        `None`；祖先目录在`with`块期间被固定。

    Raises:
        KernelError: `product_state_invalid`，父链上有链接或没有已存在的祖先；
            以及固定祖先失败的错误码。
    """
    ancestor = path
    while not ancestor.exists():
        if ancestor.is_symlink() or ancestor.is_junction() or ancestor.parent == ancestor:
            raise KernelError("product_state_invalid", "Git私有状态父链无效")
        ancestor = ancestor.parent
    root = WindowsWorkspaceRoot(ancestor)
    try:
        yield
    finally:
        root.close()
