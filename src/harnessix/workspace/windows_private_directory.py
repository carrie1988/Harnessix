"""受管Windows状态目录的私有创建；原Handle链验权，既有宽权限目录只拒绝、不修复。"""

from __future__ import annotations

import ctypes
import os
from contextlib import ExitStack
from pathlib import Path

from harnessix.workspace.windows import WindowsWorkspaceRoot, _api_path
from harnessix.workspace.windows_private_security import PrivateStateSecurity, private_state_error


def private_state_directory(path: Path, *, parents: bool = False, exist_ok: bool = False) -> None:
    """只在已锚定的父链下创建用户/SYSTEM私有、可继承的目录；不修改任何存量安全描述符。

    流程：
    1. 路径必须是绝对路径；
    2. `parents`为真时自下而上收集缺失的各级父目录；某一级“不存在却有名字”（悬空链接等）
       或到达盘符根时拒绝；
    3. 自上而下逐级创建（见`_create_directory`），每一级都经句柄链核对。

    既有目录不修复：权限过宽的既有目录直接拒绝，而不是改写它的ACL。

    Args:
        path: 要创建的目录，必须是绝对路径。
        parents: 为真时自上而下补建缺失的各级父目录，每一级都按同样的方式创建并核对。
        exist_ok: 目录已存在时是否接受；接受时仍核对它的Owner与ACL，权限过宽的既有目录被拒绝。

    Raises:
        FileExistsError: 目录已存在而`exist_ok`为假。
        KernelError: `private_state_invalid`——路径不合规、创建失败，或目录的身份、
            权限不是私有形态；以及固定父目录失败的错误码。
    """
    if not path.is_absolute():
        raise private_state_error()
    missing: list[Path] = []
    parent = path.parent
    if parents:
        while not parent.exists():
            if os.path.lexists(parent) or parent.parent == parent:
                raise private_state_error()
            missing.append(parent)
            parent = parent.parent
    for candidate in (*reversed(missing), path):
        _create_directory(candidate, exist_ok=exist_ok if candidate == path else True)


def verify_private_state_directory(path: Path) -> None:
    """只读核对一个已有的受管状态目录；核对内容与`private_state_directory`创建后的相同，不创建任何东西。

    启动预检用它提前发现权限不是私有形态的状态目录（例如用资源管理器复制过来的目录继承了上级目录的
    权限），而不是等到Agent Server里才失败。

    Args:
        path: 要核对的目录，必须是绝对路径且已存在。

    Raises:
        KernelError: `private_state_invalid`——路径不是绝对路径、不存在，或目录的身份、权限不是
            私有形态；以及固定父目录失败的错误码。
    """
    if not path.is_absolute():
        raise private_state_error()
    with ExitStack() as resources:
        root, security = _pin_parent(path, resources)
        try:
            _verify_directory(root, security, path, resources)
        except OSError:
            # 目录不存在或打不开：与权限不符一样，都不是可用的私有目录。
            raise private_state_error() from None


def _create_directory(path: Path, *, exist_ok: bool) -> None:
    """以私有安全描述符创建一级目录，再经句柄核对创建结果（见`_verify_directory`）。

    流程：
    1. 固定父目录（句柄链拒绝Reparse Point），构造私有安全描述符；
    2. 以该描述符`CreateDirectoryW`；错误码 183（`ERROR_ALREADY_EXISTS`）且`exist_ok`为真时继续，
       否则失败；
    3. 核对创建结果（`_verify_directory`）。

    Args:
        path: 要创建的目录。
        exist_ok: 目录已存在时是否接受（仍核对安全设置）。

    Raises:
        FileExistsError: 目录已存在而`exist_ok`为假。
        KernelError: `private_state_invalid`，创建或核对失败；以及固定父目录失败的错误码。
    """
    with ExitStack() as resources:
        # 第1步：固定父目录并构造私有安全描述符。
        root, security = _pin_parent(path, resources)
        kernel = root._kernel32
        kernel.CreateDirectoryW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
        kernel.CreateDirectoryW.restype = ctypes.c_int
        # 第2步：以私有描述符创建；已存在（错误码 183）时按`exist_ok`决定。
        if not kernel.CreateDirectoryW(_api_path(path), ctypes.byref(security.attributes)):
            code = ctypes.__dict__["get_last_error"]()
            if code != 183 or not exist_ok:
                raise FileExistsError if code == 183 else private_state_error()
        # 第3步：核对创建结果。
        _verify_directory(root, security, path, resources)


def _pin_parent(
    path: Path, resources: ExitStack
) -> tuple[WindowsWorkspaceRoot, PrivateStateSecurity]:
    """固定`path`的父目录（句柄链拒绝Reparse Point），并构造私有安全描述符。

    Args:
        path: 要创建或核对的目录。
        resources: 登记关闭回调的资源栈；两个对象都随它关闭。

    Returns:
        固定好的父目录与私有安全描述符。

    Raises:
        KernelError: 固定父目录失败的错误码。
    """
    root = WindowsWorkspaceRoot(path.parent)
    resources.callback(root.close)
    api = ctypes.__dict__["WinDLL"]("advapi32", use_last_error=True)
    security = PrivateStateSecurity(api, root._kernel32)
    resources.callback(security.close)
    return root, security


def _verify_directory(
    root: WindowsWorkspaceRoot, security: PrivateStateSecurity, path: Path, resources: ExitStack
) -> None:
    """经句柄核对一个已存在的目录是私有的受管目录。

    核对内容：不是Reparse Point、是目录、与沿句柄链打开的是同一个对象，并且Owner与ACL正是受保护
    且向下继承的私有形态。

    流程：
    1. 沿句柄链打开目录（不读正文），另以`READ_CONTROL`加读属性、只共享读、不跟随Reparse Point
       打开一个句柄；
    2. 该句柄所指对象必须是目录且不是Reparse Point，对象身份与句柄链末端相同
       （防止检查与使用之间被替换），安全设置必须是受保护且向下继承的私有形态。

    Args:
        root: 已固定的父目录。
        security: 私有安全描述符，提供核对。
        path: 要核对的目录。
        resources: 登记关闭回调的资源栈。

    Raises:
        KernelError: `private_state_invalid`，打开或核对失败。
    """
    kernel = root._kernel32
    chain, _ = root._open_chain(path.name, data=False)
    resources.callback(root._close_all, chain)
    handle = kernel.CreateFileW(_api_path(path), 0x20080, 1, None, 3, 0x2200000, None)
    if handle is None or handle == ctypes.c_void_p(-1).value:
        raise private_state_error()
    resources.callback(kernel.CloseHandle, handle)
    info = root._information(handle)
    if info.attributes & 0x400 or not info.attributes & 0x10:
        raise private_state_error()
    if root._object_identity(info) != root._object_identity(root._information(chain[-1])):
        raise private_state_error()
    security.verify_root(int(handle), inheritable=True)
