"""Windows Owner回执的同目录原子发布；旧读句柄保留原MAC快照，不阻塞新名称。"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.workspace.windows import WindowsWorkspaceRoot
from harnessix.workspace.windows_file_io import WindowsFileOperations


@contextmanager
def _receipt_operations(
    parent: Path,
) -> Iterator[tuple[WindowsWorkspaceRoot, WindowsFileOperations]]:
    """打开并固定回执所在目录的句柄链，供读取与发布共用；退出时回收父句柄与Root。

    流程：
    1. 以`parent`为根打开`WindowsWorkspaceRoot`；
    2. 打开从根到`parent`自身的目录句柄链并保持打开，使目录在本次操作期间不能被替换；
    3. 要求该目录位于本地固定NTFS卷上（共享盘与其他文件系统被拒绝）。
    任一步失败时已打开的资源按相反顺序关闭，异常原样传出。

    Args:
        parent: 回执所在的Run目录，绝对路径。

    Yields:
        （Root，基于同一`kernel32`的文件操作对象）；退出`with`时两者都已关闭。

    Raises:
        KernelError: `delivery_platform_unsupported`，卷不是本地固定NTFS；以及打开Root或句柄链
            失败时的错误。
    """
    with ExitStack() as resources:
        root = WindowsWorkspaceRoot(parent)
        resources.callback(root.close)
        chain, _ = root._open_chain(".", data=False)
        resources.callback(root._close_all, chain)
        operations = WindowsFileOperations(root._kernel32)
        operations.require_local_ntfs(chain[-1], root.path.anchor)
        yield root, operations


@contextmanager
def open_owner_receipt(path: Path) -> Iterator[int]:
    """以只读、允许名称被替换的共享方式打开当前回执，交出CRT文件描述符。

    仅Receipt允许名称替换共享；只读、无Write共享，旧FD保留原MAC快照：Owner发布新回执时把临时
    文件改名覆盖`receipt.json`，已打开的读句柄仍指向旧文件对象，读到的是完整的旧回执，不会读到
    写了一半的新回执。

    流程：
    1. 固定父目录句柄链（`_receipt_operations`）；
    2. 以只读、只共享Delete的方式打开现有回执；
    3. 核对句柄（`_verify_receipt_handle`），再把Win32句柄转成CRT描述符；第3步失败时关闭
       Win32句柄后原样抛出；
    4. 交出描述符，退出时`os.close`它（CRT关闭时一并关闭Win32句柄）。

    Args:
        path: 回执文件路径（`<Run目录>/receipt.json`）；先转成绝对路径。

    Yields:
        只读的CRT文件描述符。

    Raises:
        FileNotFoundError: 回执不存在。
        OSError: 打开失败；以`winerror`携带原Win32错误码，供`owner_receipt`识别瞬时共享冲突
            并重试。
        KernelError: `process_owner_receipt_changed`，回执名称在打开后被替换；以及
            `_receipt_operations`的错误。
        ValueError: 回执不是单链接的普通文件。
    """
    import msvcrt

    path = Path(os.path.abspath(path))
    with _receipt_operations(path.parent) as (root, operations):
        try:
            handle = operations.open_existing(path, replace=True)
        except OSError as error:
            # 共享端口以数值Win32码报告IO；投影成CRT/Win32标准异常供原有界重试识别。
            raise OSError(0, "Windows Owner回执读取失败", None, error.errno or 0) from None
        if handle is None:
            raise FileNotFoundError("Process owner回执不存在")
        try:
            _verify_receipt_handle(root, handle)
            descriptor = int(
                msvcrt.__dict__["open_osfhandle"](handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            )
        except BaseException:
            root._kernel32.CloseHandle(handle)
            raise
        # open_osfhandle成功后所有权移交CRT；不能再CloseHandle造成双重关闭。
        try:
            yield descriptor
        finally:
            os.close(descriptor)


def _verify_receipt_handle(root: WindowsWorkspaceRoot, handle: int) -> None:
    """核对打开的回执句柄指向Run目录里、仍有名称的单链接普通文件。

    不接受无名称的旧对象；只允许读取端在原预算内重新绑定当前名称：链接数为 0 说明打开之后回执
    已被新回执替换，报`process_owner_receipt_changed`，`owner_receipt`的读取会在重试预算内重读。

    流程：
    1. 属性不能是重解析点或目录，链接数为 0 时报名称已周转，链接数不是 1（硬链接）时拒绝；
    2. 句柄的最终路径必须在Root之下；这一步失败时若链接数已变为 0，同样报名称已周转，
       否则原样抛出。

    Args:
        root: 固定了Run目录的Root。
        handle: 刚打开的回执Win32句柄，调用方负责关闭。

    Raises:
        ValueError: 回执是重解析点、目录或有多个硬链接。
        KernelError: `process_owner_receipt_changed`，回执名称已被替换；以及路径越出Root时的错误。
        OSError: 读取句柄信息或最终路径失败。
    """
    info = root._information(handle)
    # 0x400 是`FILE_ATTRIBUTE_REPARSE_POINT`（符号链接、挂载点等），0x10 是
    # `FILE_ATTRIBUTE_DIRECTORY`；两者都不是Owner写出的普通回执文件。
    if info.attributes & (0x400 | 0x10):
        raise ValueError("Process owner回执不是普通文件")
    if info.links == 0:
        raise KernelError("process_owner_receipt_changed", "Process owner回执名称已周转")
    if info.links != 1:
        raise ValueError("Process owner回执不是单链接文件")
    try:
        root._assert_under_root(root._final_path(handle))
    except (OSError, KernelError):
        # 名称切换可能发生于首次元数据之后；仍不接受失去名称的对象。
        # 只有同一Handle已无链接才重取快照，越界或其他IO故障保持原拒绝。
        if root._information(handle).links == 0:
            raise KernelError(
                "process_owner_receipt_changed", "Process owner回执名称已周转"
            ) from None
        raise


def publish_owner_receipt(path: Path, body: bytes) -> None:
    """在同一目录里先写临时文件、再按句柄改名覆盖，原子发布一份回执。

    复用已有NT写端口；仅调用方已限长的回执，不执行路径fallback或未决重试。

    流程：
    1. 固定父目录句柄链；
    2. 排他创建临时文件`.<回执名>.tmp-<Owner进程ID>`，句柄登记为退出时关闭；
    3. 写入全部内容并Flush；
    4. 按临时文件句柄改名为回执名，替换已有回执；已打开旧回执的读者不受影响。
    第3步失败（尚未尝试改名）时按句柄删除临时文件，删除失败则保留它，不掩盖原异常；第4步
    失败时不删除，因为句柄可能已经绑定到发布后的名称。两种情况都原样抛出原异常。

    Args:
        path: 回执文件路径（`<Run目录>/receipt.json`）；先转成绝对路径。
        body: 完整的签名回执字节，调用方已核对不超过回执大小上限。

    Raises:
        OSError: 创建、写入或改名失败。
        KernelError: `_receipt_operations`或文件操作报告的错误。
    """
    path = Path(os.path.abspath(path))
    # 临时名带Owner进程ID，同一目录里不同进程的临时文件不会重名。
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    with _receipt_operations(path.parent) as (root, operations), ExitStack() as resources:
        handle = operations.create_temporary(temporary)
        resources.callback(root._kernel32.CloseHandle, handle)
        rename_attempted = False
        try:
            operations.write_and_flush(handle, body)
            # 与旧读者共存，但不是修改旧文件；名称切换后新读者取得新MAC快照。
            rename_attempted = True
            operations.rename(handle, path.name, replace=True)
        except BaseException:
            if not rename_attempted:
                try:
                    operations.delete(handle)
                except (OSError, KernelError):
                    # 清理失败保留临时对象；不能掩盖原故障或沿路径删除后继对象。
                    pass
            # NT未决/错误不得自动删Handle：它可能已经绑定发布后的名称。
            raise
