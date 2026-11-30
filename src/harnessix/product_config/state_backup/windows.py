"""Windows私有状态发布：复用原同目录NT句柄Rename，不重开被锚定的父目录。"""

from __future__ import annotations

import os
from contextlib import ExitStack
from pathlib import Path
from typing import cast

from harnessix.domain.errors import KernelError
from harnessix.product_config.session_key.windows_files import WindowsKeyFiles
from harnessix.workspace.windows import WindowsWorkspaceRoot
from harnessix.workspace.windows_file_io import WindowsFileOperations
from harnessix.workspace.windows_private_security import PrivateStateSecurity


def publish_private_object(source: Path, target: Path) -> None:
    """在Windows上把私有的`source`不可覆盖地改名为同一父目录下的`target`。

    只处理同一私有父目录里已有的文件或目录；不覆盖、不复制、不共享DELETE、不重试。

    流程：
    1. 要求两个路径都是绝对路径且父目录相同（按平台规范大小写比较）；
    2. 打开父目录句柄链，要求它位于本地NTFS卷；
    3. 以可删除方式打开`source`，拒绝重解析点（属性`0x400`）与硬链接数不为 1 的文件，
       并按目录或文件核对私有安全描述符；
    4. 经源句柄改名为`target.name`，`replace=False`时目标已存在即失败。

    Args:
        source: 已写好的临时目录或文件，绝对路径。
        target: 发布后的名字，绝对路径，必须尚不存在。

    Raises:
        KernelError: `product_backup_files_invalid`，任一步检查不通过或改名失败
            （`OSError`、`ValueError`都转成这个错误）。
    """
    if (
        not source.is_absolute()
        or not target.is_absolute()
        or os.path.normcase(str(source.parent)) != os.path.normcase(str(target.parent))
    ):
        raise _invalid()
    try:
        with ExitStack() as resources:
            root = WindowsWorkspaceRoot(target.parent)
            resources.callback(root.close)
            chain, _ = root._open_chain(".", data=False)
            resources.callback(root._close_all, chain)
            operations = WindowsFileOperations(root._kernel32)
            operations.require_local_ntfs(chain[-1], root.path.anchor)
            files = WindowsKeyFiles(root, security_factory=PrivateStateSecurity)
            resources.callback(files.close)
            security = cast(PrivateStateSecurity, files.security)
            handle = operations.open_existing(source, delete=True)
            if handle is None:
                raise _invalid()
            resources.callback(root._kernel32.CloseHandle, handle)
            info = root._information(handle)
            # 0x400是`FILE_ATTRIBUTE_REPARSE_POINT`，0x10是`FILE_ATTRIBUTE_DIRECTORY`。
            if info.attributes & 0x400 or (not info.attributes & 0x10 and info.links != 1):
                raise _invalid()
            if info.attributes & 0x10:
                security.verify_root(handle)
            else:
                security.verify(handle)
            # 原事务端口通过源Handle定位同一父目录，flags=0禁止替换；不走MoveFileEx路径重开。
            operations.rename(handle, target.name, replace=False)
    except (OSError, ValueError):
        raise _invalid() from None


def _invalid() -> KernelError:
    """构造与`files.file_error`同码同文的统一错误（`product_backup_files_invalid`）。

    Returns:
        错误码为`product_backup_files_invalid`的`KernelError`，由调用方抛出。
    """
    return KernelError("product_backup_files_invalid", "产品备份文件权限、身份或容量无效")
