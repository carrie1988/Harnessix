"""产品预检的状态目录私有检查：已有的状态目录与Store目录必须是Harnessix设定的私有目录。

此前Windows上的预检不看Store目录的权限：用资源管理器复制过来的状态目录继承了上级目录的权限，
预检和doctor都显示通过，到Agent Server打开它时才失败，用户只看到`server_closed`。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Final

from harnessix.domain.errors import KernelError
from harnessix.product_runtime.preflight.support import PreflightRecorder

# 状态目录私有检查的检查标识。
STATE_PRIVACY_CHECK_ID: Final = "product_state_private"
# 目录不是私有目录时的原因码。
NOT_PRIVATE_CODE: Final = "product_state_not_private"
# 目录不是私有目录时的修复标识；界面据此说明常见原因（目录是复制过来的）和改法
# （`product_ui/preflight_text.py`）。
USE_PRIVATE_STATE_REMEDIATION: Final = "use_private_state_directory"


def check_state_privacy(
    state_directory: Path, store_directory: Path | None, recorder: PreflightRecorder
) -> None:
    """登记必需项`product_state_private`：已存在的状态目录与Store目录都必须是私有目录。

    规则与真正打开它们时相同，只读，不创建也不修复：
    - 状态目录（客户端状态）：POSIX上属于当前用户且权限恰为0700；Windows上不要求（见
      `_is_private_state_directory`）。
    - Store目录：POSIX上属于当前用户、组与其他用户没有任何权限；Windows上Owner是当前用户，
      ACL是Harnessix创建时设定的受保护、向下继承的私有形态（`verify_private_state_directory`）。
    不存在的目录记为符合（打开时按私有形态创建）；是链接或不是目录的路径留给`product_state_layout`
    报告，这里不重复。不符合时记为失败，原因码`product_state_not_private`，修复标识
    `use_private_state_directory`；检查自身出现意外异常时记为失败，原因码`product_internal_failure`。

    Args:
        state_directory: 产品状态目录。
        store_directory: 产品各Store所在的目录（`harnessix code`状态目录下的`runtime`）；None表示
            调用方不要求检查（`agent-server`打开状态目录时自行核对）。
        recorder: 登记检查结果的记录器。
    """
    began = recorder.started()
    try:
        private = _is_private_state_directory(state_directory) and (
            store_directory is None or _is_private_store_directory(store_directory)
        )
    except Exception:
        recorder.record(
            STATE_PRIVACY_CHECK_ID,
            "state",
            "required",
            "failed",
            "product_internal_failure",
            None,
            began,
        )
        return
    recorder.record(
        STATE_PRIVACY_CHECK_ID,
        "state",
        "required",
        "passed" if private else "failed",
        "product_state_private_ready" if private else NOT_PRIVATE_CODE,
        None if private else USE_PRIVATE_STATE_REMEDIATION,
        began,
    )


def _is_private_state_directory(path: Path) -> bool:
    """判断状态目录是否符合客户端状态的私有要求；不存在或不是真实目录时视为符合。

    POSIX上须属于当前用户且权限恰为0700（`product_ui.state_file.prepare_private_directory`的规则）。
    Windows上客户端状态目录不设私有ACL，需要私有的是其下的Store目录，这里总视为符合。

    Args:
        path: 产品状态目录。

    Returns:
        符合要求时为真。
    """
    info = _real_directory_stat(path)
    if info is None or os.name != "posix":
        return True
    return info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700


def _is_private_store_directory(path: Path) -> bool:
    """判断Store目录是否符合Agent Server打开它时的私有要求；不存在或不是真实目录时视为符合。

    规则同`product_runtime.server._private_root`：POSIX上属于当前用户、组与其他用户没有任何权限；
    Windows上由`verify_private_state_directory`核对Owner与ACL。

    Args:
        path: Store目录。

    Returns:
        符合要求时为真。
    """
    info = _real_directory_stat(path)
    if info is None:
        return True
    if os.name == "nt":
        from harnessix.workspace.windows_private_directory import verify_private_state_directory

        try:
            verify_private_state_directory(path.absolute())
        except KernelError:
            return False
        return True
    return info.st_uid == os.getuid() and not info.st_mode & 0o077


def _real_directory_stat(path: Path) -> os.stat_result | None:
    """取真实目录的`lstat`；路径不存在、是链接或Junction、不是目录时返回None。

    Args:
        path: 要查看的路径。

    Returns:
        真实目录的`lstat`结果；否则None。
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    is_junction = bool(getattr(path, "is_junction", lambda: False)())
    if stat.S_ISLNK(info.st_mode) or is_junction or not stat.S_ISDIR(info.st_mode):
        return None
    return info
