"""Windows全状态锁端口：原生逐段Handle、私有DACL及不共享锁文件，不作路径回退。"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from harnessix.product_config.session_key.windows_files import WindowsKeyFiles
from harnessix.workspace.windows import WindowsWorkspaceRoot


def prepare_state_parent(state_root: Path) -> None:
    """创建状态目录缺失的各级父目录：先锚定已存在的原生父链，再逐级创建私有目录。

    不能先`mkdir`再检查：路径上若有Junction，创建会穿过它落到别处。所以先向上找到最近的已存在
    祖先（途中遇到符号链接或Junction即失败），用原生句柄打开它，再自上而下逐级创建并打开。

    Args:
        state_root: 规范化前的状态目录绝对路径。

    Raises:
        OSError: 途中遇到符号链接或Junction，或一直找到卷根都不存在。
        KernelError: 原生句柄或私有目录创建、核对失败。
    """
    missing: list[Path] = []
    ancestor = state_root.parent
    while not ancestor.exists():
        if ancestor.is_symlink() or bool(getattr(ancestor, "is_junction", lambda: False)()):
            raise OSError
        missing.append(ancestor)
        if ancestor.parent == ancestor:
            raise OSError
        ancestor = ancestor.parent
    with ExitStack() as resources:
        root = WindowsWorkspaceRoot(ancestor)
        resources.callback(root.close)
        files = WindowsKeyFiles(root)
        resources.callback(files.close)
        for path in reversed(missing):
            files.create_directory(path)
            handle = files.open(path, directory=True)
            resources.callback(files.kernel.CloseHandle, handle)


@contextmanager
def open_state_owner(state_root: Path, anchor: Path) -> Iterator[tuple[int, Callable[[], None]]]:
    """不持有待恢复Root的句柄；只固定根外父链和私有锚点，允许未来停机Root切换。

    创建（如缺失）并打开锚点目录，独占打开其中的`.lock`；另一个进程持有时以
    `KernelError("publication_key_busy")`失败，由调用方转成“状态忙”。

    Args:
        state_root: 规范化的状态目录地址；只固定它的父目录。
        anchor: 锚点目录，必须与`state_root`同一父目录。

    Yields:
        锁文件的CRT描述符，以及一个复核函数：重新核对锚点与锁文件的Owner、DACL和对象身份，
        不符时抛出`OSError`或`KernelError`。退出上下文时关闭全部句柄。
    """
    with ExitStack() as resources:
        # 宿主运行期间一直固定状态父目录：允许TUI在同一目录内原子改名客户端状态。
        root = WindowsWorkspaceRoot(state_root.parent, allow_renames_inside=True)
        resources.callback(root.close)
        files = WindowsKeyFiles(root)
        resources.callback(files.close)
        files.create_directory(anchor)
        chain, _final_path = root._open_chain(anchor.name)
        resources.callback(root._close_all, chain)
        directory = files.open(anchor, directory=True)
        resources.callback(files.kernel.CloseHandle, directory)
        directory_identity = root._object_identity(root._information(directory))
        descriptor = files.lock(anchor / ".lock")
        resources.callback(os.close, descriptor)

        import msvcrt

        handle = msvcrt.get_osfhandle(descriptor)  # type: ignore[attr-defined]
        lock_identity = root._object_identity(root._information(handle))

        def checkpoint() -> None:
            """复核锚点与锁文件的安全描述符与对象身份，并拒绝重解析点、目录与多链接的锁文件。

            属性掩码`0x410`是`FILE_ATTRIBUTE_REPARSE_POINT`加`FILE_ATTRIBUTE_DIRECTORY`。

            Raises:
                OSError: 对象身份变化，或锁文件属性、链接数不符。
                KernelError: 安全描述符不符合私有要求。
            """
            files.security.verify(directory)
            files.security.verify(handle)
            info = root._information(handle)
            if (
                directory_identity != root._object_identity(root._information(directory))
                or lock_identity != root._object_identity(info)
                or info.attributes & 0x410
                or info.links != 1
            ):
                raise OSError

        checkpoint()
        yield descriptor, checkpoint
