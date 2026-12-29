"""停机备份：整体复制状态目录，用摘要证明复制一致。

备份自身不能证明可信，因此清单的摘要另存在状态目录之外，验真与恢复时核对。
"""

import hashlib
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import ContractModel, utc_now
from harnessix.host.postgres import workspace_postgres
from harnessix.product_config.private_json import write_private_json
from harnessix.product_state.owner import owner_lock_path, product_state_owner
from harnessix.product_state.version import require_current_state

# 备份目录中清单的文件名。
_MANIFEST = "manifest.json"
# 备份目录中状态副本的目录名。
STATE = "state"


# 一个文件。路径相对于状态目录。
class StateFile(ContractModel):
    # 相对路径，使用 `/` 分隔。
    path: str
    # 文件大小。
    size_bytes: int = Field(ge=0)
    # 内容的摘要，十六进制。
    sha256: str


# 一个目录里的全部内容。数据库要求空目录也存在，因此目录单独列出。
class StateContents(ContractModel):
    # 全部目录的相对路径，按字典序排列。
    directories: tuple[str, ...]
    # 全部文件，按路径排列。
    files: tuple[StateFile, ...]

    @property
    def size_bytes(self) -> int:
        """全部文件的字节数。"""
        return sum(file.size_bytes for file in self.files)


# 一份备份的清单。
class BackupManifest(ContractModel):
    # 清单的格式版本。
    spec_version: Literal["harnessix.product-state-backup/v2"] = "harnessix.product-state-backup/v2"
    # 备份的编号，每次备份都不同。
    backup_id: UUID
    # 备份完成的时间。
    created_at: AwareDatetime
    # 状态副本中应有的内容，验真与恢复时逐项核对。
    contents: StateContents


class Deadline:
    """一次操作的时限。"""

    def __init__(self, seconds: float) -> None:
        """从现在开始计时。

        Args:
            seconds: 最多持续多少秒。
        """
        self._ends = time.monotonic() + seconds

    def check(self) -> None:
        """要求还没有超时。

        Raises:
            KernelError: 已经超时。
        """
        if time.monotonic() >= self._ends:
            raise KernelError(
                "product_state_timeout", "没有在时限内完成，可以用 --timeout 指定更长的时间"
            )


def backup_state(state: Path, destination: Path, deadline: Deadline) -> BackupManifest:
    """备份状态目录。

    Args:
        state: 状态目录，不能正在使用。
        destination: 备份目录，不能已经存在，上级目录必须存在。
        deadline: 时限。

    Returns:
        清单。

    Raises:
        KernelError: 状态目录没有数据或正在使用，备份目录不可用，或复制的内容不一致。
        OSError: 不能读写文件。
    """
    target = destination.parent.resolve(strict=True) / destination.name
    if not (state / "postgres").is_dir():
        raise KernelError("product_backup_state_invalid", "状态目录里没有可以备份的数据")
    with product_state_owner(state) as root:
        require_current_state(root)
        _require_separate(target, root)
        workspace_postgres(root).stop()
        with tempfile.TemporaryDirectory(prefix=".harnessix-backup-", dir=target.parent) as name:
            draft = Path(name) / "backup"
            draft.mkdir(mode=0o700)
            contents = copy_state(root, draft / STATE, deadline)
            manifest = BackupManifest(backup_id=uuid4(), created_at=utc_now(), contents=contents)
            write_private_json(draft / _MANIFEST, manifest.model_dump(mode="json"))
            # 备份包含会话内容，防止被提交到 Git。
            (draft / ".gitignore").write_text("*\n")
            receipt = {"manifest_sha256": _sha256(draft / _MANIFEST)}
            write_private_json(_receipt(root, manifest.backup_id), receipt)
            draft.rename(target)
    return manifest


def verify_backup(state: Path, backup: Path, deadline: Deadline) -> BackupManifest:
    """核对备份与备份时的记录一致。不修改任何文件，状态目录可以已经不存在。

    Args:
        state: 备份的来源。
        backup: 备份目录。
        deadline: 时限。

    Returns:
        清单。

    Raises:
        KernelError: 不是本机为这个状态目录创建的备份，或内容已经改变。
        OSError: 不能读取文件。
    """
    try:
        body = (backup / _MANIFEST).read_bytes()
        manifest = BackupManifest.model_validate_json(body)
    except FileNotFoundError, ValidationError:
        raise KernelError("product_backup_invalid", "备份目录里没有当前版本的清单") from None
    receipt = _receipt(state.resolve(), manifest.backup_id)
    recorded = receipt.read_text() if receipt.is_file() else ""
    if hashlib.sha256(body).hexdigest() not in recorded:
        raise KernelError("product_backup_untrusted", "这份备份不是由本机的这个状态目录创建的")
    if measure(backup / STATE, deadline) != manifest.contents:
        raise KernelError("product_backup_changed", "备份的内容与创建时不一致")
    return manifest


def copy_state(source: Path, target: Path, deadline: Deadline) -> StateContents:
    """复制整个目录，并核对两边一致。

    Args:
        source: 来源，期间不能有进程写入。
        target: 新目录。
        deadline: 时限。

    Returns:
        复制的内容。

    Raises:
        KernelError: 内容不一致，或已经超时。
        OSError: 不能读写文件。
    """
    shutil.copytree(source, target, ignore=_sockets, copy_function=_copying(deadline))
    contents = measure(target, deadline)
    if contents != measure(source, deadline):
        raise KernelError("product_backup_changed", "复制期间内容发生了变化")
    return contents


def _sockets(directory: str, names: list[str]) -> list[str]:
    """找出数据库被强行终止时留下的套接字，它们不是数据，也不能复制。

    Args:
        directory: 目录。
        names: 其中的名称。

    Returns:
        套接字的名称。
    """
    return [name for name in names if Path(directory, name).is_socket()]


def _copying(deadline: Deadline) -> Callable[[str, str], str]:
    """得出复制一个文件并写入磁盘的函数。

    Args:
        deadline: 时限。

    Returns:
        供 `shutil.copytree` 使用的函数。
    """

    def copy(source: str, target: str) -> str:
        """复制一个文件。

        Args:
            source: 来源。
            target: 目标。

        Returns:
            目标。
        """
        deadline.check()
        shutil.copy2(source, target)
        descriptor = os.open(target, os.O_RDWR)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return target

    return copy


def measure(root: Path, deadline: Deadline) -> StateContents:
    """得出一个目录里的全部内容。

    Args:
        root: 目录。
        deadline: 时限。

    Returns:
        目录与文件，按路径排序。

    Raises:
        KernelError: 已经超时。
        OSError: 不能读取文件。
    """
    directories, files = [], []
    # 以 root 运行时，数据库目录是符号链接。
    for name, children, names in os.walk(root, followlinks=True):
        directory = Path(name)
        directories += [(directory / child).relative_to(root).as_posix() for child in children]
        for path in (directory / file for file in set(names).difference(_sockets(name, names))):
            deadline.check()
            files.append(
                StateFile(
                    path=path.relative_to(root).as_posix(),
                    size_bytes=path.stat().st_size,
                    sha256=_sha256(path),
                )
            )
    return StateContents(
        directories=tuple(sorted(directories)),
        files=tuple(sorted(files, key=lambda file: file.path)),
    )


def _sha256(path: Path) -> str:
    """得出文件的摘要。

    Args:
        path: 文件。

    Returns:
        十六进制的 SHA-256。
    """
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _receipt(root: Path, backup_id: UUID) -> Path:
    """得出备份记录的位置。

    Args:
        root: 状态目录。
        backup_id: 备份编号。

    Returns:
        在状态目录之外的文件，因此状态目录丢失后仍能验真。
    """
    return owner_lock_path(root).parent / f"backup-{backup_id}.json"


def _require_separate(target: Path, root: Path) -> None:
    """要求备份目录是新的，并且与状态目录互不包含。

    Args:
        target: 备份目录。
        root: 状态目录。

    Raises:
        KernelError: 不符合要求。
    """
    if os.path.lexists(target):
        raise KernelError("product_backup_exists", "备份目录已经存在，不会覆盖它")
    for own in (root, owner_lock_path(root).parent):
        if target.is_relative_to(own) or own.is_relative_to(target):
            raise KernelError("product_backup_overlap", "备份目录不能放在状态目录里面")
