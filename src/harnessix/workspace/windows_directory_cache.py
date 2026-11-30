"""一次读取操作内复用已打开、已核对的目录句柄（Beta Issue #21）。

Windows上读每个文件都要从根逐段打开父目录，再打开文件本身；16000个文件的整仓搜索
约需9秒，超过5秒读取时限（ADR 0160之后在Windows真机上的测量）。这里每个目录在一次
读取操作里只打开并核对一次（不是Reparse Point、是目录、最终路径在根下），其下的文件
只打开文件这一段；文件本身的核对（不跟随Reparse Point、单一硬链接、最终路径在根下）不变。

- 目录句柄与会话根相同，共享读写、不共享删除：编辑器与构建工具仍可在这些目录里新建、
  改名文件，但这些目录本身在这次操作期间不能被改名、删除或换成Junction，按路径打开
  其下的文件仍解析到核对过的目录。
- 根与POSIX的固定根（ADR 0160）相同，开头与结尾按路径各核对一次身份；根之上的某一级
  在操作期间被替换，结尾报workspace_changed，这次结果作废。
- 目录数达到上限，或打开目录、文件时遇到意外的系统错误，返回None，由调用方走完整路径。
- 缓存只属于一次操作，结束时全部关闭。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Final

from harnessix.domain.errors import KernelError
from harnessix.workspace.paths import normalize_workspace_path
from harnessix.workspace.windows import (
    _FILE_ATTRIBUTE_DIRECTORY,
    _FILE_ATTRIBUTE_REPARSE_POINT,
    WindowsWorkspaceRoot,
    _observe_opened,
    _Observed,
)

# 一次读取操作最多缓存的目录句柄数：8192 个；达到后其余路径由调用方走完整的句柄链。
# 上限防止整仓搜索在一次操作里占用过多系统句柄。
MAX_CACHED_DIRECTORIES: Final = 8192


class DirectoryHandles:
    """一次读取操作内已核对的目录句柄，按工作区内的相对路径保存。

    由Windows读取端口（`tools.windows_read_port.directory_scope`）在一次读取操作开始时创建，
    放在`ReadOperation.windows_directories`里，操作结束时`verify_root`再`close`。
    只在执行该操作的线程上使用，不做并发保护。

    安全边界：缓存的目录句柄共享读写、不共享删除，操作期间这些目录不能被改名、删除或换成Junction，
    因此按路径打开其下文件时解析到的仍是核对过的目录；文件本身仍按完整规则核对（不是Reparse
    Point、单一硬链接、最终路径在根下）。根之上的各级只在开头与结尾按路径核对，
    期间被替换时本次结果作废。
    """

    def __init__(self, root: WindowsWorkspaceRoot) -> None:
        """创建空缓存。

        Args:
            root: 本次操作所用的Windows原生根；缓存不拥有它，不负责关闭它。
        """
        self._root = root
        # 已核对的目录句柄：键是规范化的相对路径，值是句柄。
        self._handles: dict[str, int] = {}
        # 本次操作是否已按路径核对过根；只有用过缓存才需要在结尾再核对一次。
        self._root_checked = False

    def observe(
        self,
        path: str,
        *,
        include_content: bool,
        max_bytes: int,
        checkpoint: Callable[[], None] | None,
    ) -> _Observed | None:
        """尝试经缓存的目录句柄观察一个文件或目录；不能复用时返回`None`，由调用方走完整路径。

        流程：
        1. 根本身（`.`）不走缓存；第一次使用前按路径核对根，打不开时返回`None`；
        2. 确保父目录及其各级祖先的句柄都已打开并核对（`_directory`）；
           达到上限或打不开时返回`None`；
        3. 按路径打开目标（不跟随Reparse Point，不共享删除）；打不开时返回`None`；
        4. 目标是Reparse Point时拒绝，否则按`_observe_opened`的完整规则观察；目标句柄在返回前关闭。

        Args:
            path: 相对根的逻辑路径。
            include_content: 为假时不读文件正文。
            max_bytes: 文件正文的字节上限。
            checkpoint: 检查点；`None`表示不检查。

        Returns:
            观察结果；不能复用缓存时为`None`。

        Raises:
            KernelError: `workspace_path_denied`（Reparse Point、最终路径在根外、
                多硬链接等）、`workspace_wrong_file_type`、`workspace_changed`
                （根已变化）、`workspace_snapshot_limit`、`workspace_observation_failed`
                （打开目标后出现系统错误）。
        """

        # 第1步：根本身不走缓存；首次使用前核对根。
        normalized = normalize_workspace_path(path, "windows")
        if normalized == "." or not self._check_root():
            return None
        # 第2步：父目录及各级祖先的句柄。
        parent = normalized.rpartition("/")[0]
        if parent and not self._directory(parent, checkpoint):
            return None
        root = self._root
        # 第3步：按路径打开目标。
        try:
            handle = root._open(_absolute(root, normalized), data=include_content)
        except OSError:
            return None
        # 第4步：拒绝Reparse Point，按完整规则观察，并关闭目标句柄。
        try:
            if root._information(handle).attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise KernelError("workspace_path_denied", "Windows路径包含Reparse Point或Junction")
            return _observe_opened(
                root,
                [handle],
                root._final_path(handle),
                normalized,
                include_content=include_content,
                max_bytes=max_bytes,
                checkpoint=checkpoint,
            )
        except OSError:
            raise KernelError("workspace_observation_failed", "Windows资源观察失败") from None
        finally:
            root._close_all([handle])

    def close(self) -> None:
        """关闭本次操作缓存的全部目录句柄；可重复调用。"""
        handles, self._handles = list(self._handles.values()), {}
        self._root._close_all(handles)

    def verify_root(self) -> None:
        """结尾按路径再核对一次根；只有本次操作用过缓存才需要。

        Raises:
            KernelError: `workspace_changed`，根打不开或已被替换，本次结果作废。
        """

        if self._root_checked and not _root_reachable(self._root):
            raise KernelError("workspace_changed", "Windows Workspace根已经变化")

    def _check_root(self) -> bool:
        """第一次使用前按路径核对根的身份与最终路径（与完整路径的核对相同）；之后不再重复。

        Returns:
            根已核对通过时返回真；根按路径打不开时返回假。

        Raises:
            KernelError: `workspace_changed`，根已被替换。
        """

        self._root_checked = self._root_checked or _root_reachable(self._root)
        return self._root_checked

    def _directory(self, normalized: str, checkpoint: Callable[[], None] | None) -> bool:
        """确保该目录及其各级父目录的句柄已打开并核对过；达到上限或打不开时返回False。

        从最上一级开始递归，已缓存的直接返回；每打开一个新目录之前调用一次检查点。

        Args:
            normalized: 规范化的目录相对路径（非空、不是`.`）。
            checkpoint: 检查点；`None`表示不检查。

        Returns:
            该目录与其全部祖先都已缓存时返回真，否则返回假。

        Raises:
            KernelError: `workspace_path_denied`、`workspace_wrong_file_type`，
                某一级目录不符合要求。
        """
        if normalized in self._handles:
            return True
        parent = normalized.rpartition("/")[0]
        if parent and not self._directory(parent, checkpoint):
            return False
        if len(self._handles) >= MAX_CACHED_DIRECTORIES:
            return False
        if checkpoint is not None:
            checkpoint()
        handle = _open_verified_directory(self._root, normalized)
        if handle is None:
            return False
        self._handles[normalized] = handle
        return True


def _root_reachable(root: WindowsWorkspaceRoot) -> bool:
    """按路径打开根并核对身份与最终路径；根已变化时报workspace_changed，打不开返回False。

    Args:
        root: Windows原生根。

    Returns:
        核对通过返回真；按路径打不开（系统错误）返回假。

    Raises:
        KernelError: `workspace_changed`，根已被替换；`workspace_path_denied`，路径上出现
            Reparse Point。
    """

    try:
        handles, _ = root._open_chain(".", data=False)
    except OSError:
        return False
    root._close_all(handles)
    return True


def _open_verified_directory(root: WindowsWorkspaceRoot, normalized: str) -> int | None:
    """打开一个目录并核对：不是Reparse Point、是目录、最终路径在根下。系统错误返回None。

    目录以共享读写、不共享删除的方式打开（与会话根相同）。

    Args:
        root: Windows原生根。
        normalized: 规范化的目录相对路径。

    Returns:
        核对通过的目录句柄，由缓存持有；打开或取信息出现系统错误时返回`None`（句柄已关闭）。

    Raises:
        KernelError: `workspace_path_denied`（Reparse Point或最终路径在根外）、
            `workspace_wrong_file_type`（不是目录）；句柄已关闭。
    """

    try:
        handle = root._open(_absolute(root, normalized), data=False, directory=True)
    except OSError:
        return None
    try:
        info = root._information(handle)
        if info.attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise KernelError("workspace_path_denied", "Windows路径包含Reparse Point或Junction")
        if info.attributes & _FILE_ATTRIBUTE_DIRECTORY == 0:
            raise KernelError("workspace_wrong_file_type", "Windows路径父段不是目录")
        root._assert_under_root(root._final_path(handle))
    except OSError:
        root._close_all([handle])
        return None
    except BaseException:
        root._close_all([handle])
        raise
    return handle


def _absolute(root: WindowsWorkspaceRoot, normalized: str) -> Path:
    """把规范化的相对路径拼成根下的宿主路径。

    Args:
        root: Windows原生根。
        normalized: 规范化的相对路径（以`/`分隔）。

    Returns:
        `root.path`下对应的路径。
    """
    return root.path / Path(*normalized.split("/"))
