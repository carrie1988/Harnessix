"""产品全状态Owner：根外稳定锁覆盖目录准备、全部Store及Provider生命周期。"""

from __future__ import annotations

import hashlib
import os
import stat
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.domain.file_lock import acquire_exclusive_file_lock
from harnessix.product_config.private_directory import make_private_directories


def state_owner_anchor(state_root: Path) -> Path:
    """从根目录地址派生外部锁目录；折叠名称宁可多互斥，不允许大小写别名绕过。

    锚点是状态目录的同级目录`.harnessix-state-owner-<摘要>`，摘要取自目录名（NFC规范化并
    折叠大小写后）的SHA-256。锁、备份回执与恢复Journal都放在锚点里，因此整体替换状态目录
    不会带走它们。本函数只计算路径，不创建目录。
    """
    name = unicodedata.normalize("NFC", state_root.name).casefold()
    digest = hashlib.sha256(os.fsencode(name)).hexdigest()
    return state_root.parent / (".harnessix-state-owner-" + digest)


def _state_address(path: Path) -> Path:
    """把状态目录路径规范成绝对地址，并准备好它的父目录；状态目录本身不创建。

    状态目录已存在时必须是真实目录，不能是符号链接、Junction或其他Reparse Point；UNC路径
    不受支持。POSIX上只解析父目录里的链接，末段名字保持原样；Windows上先用原生句柄逐段
    确认父链里没有Reparse Point，再解析完整路径。

    Raises:
        OSError: 路径不符合以上要求，或父目录无法创建与核对。
    """
    candidate = Path(os.path.abspath(path))
    if not candidate.name or (os.name == "nt" and str(candidate).startswith("\\\\")):
        raise OSError
    if (
        candidate.exists()
        or candidate.is_symlink()
        or bool(getattr(candidate, "is_junction", lambda: False)())
    ):
        info = candidate.lstat()
        if not stat.S_ISDIR(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400):
            raise OSError
    if os.name == "nt":
        # 在resolve扩展短名称之前先使用原生逐段Handle拒绝Reparse别名。
        from harnessix.product_config.state_owner.windows import prepare_state_parent
        from harnessix.workspace.windows import WindowsWorkspaceRoot

        prepare_state_parent(candidate)
        bound = WindowsWorkspaceRoot(candidate if candidate.exists() else candidate.parent)
        try:
            return candidate.resolve(strict=False)
        finally:
            bound.close()
    make_private_directories(candidate.parent)
    return candidate.parent.resolve(strict=True) / candidate.name


def _lock_identity(descriptor: int) -> tuple[int, ...]:
    info = os.fstat(descriptor)
    return info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size


def _lock_body(descriptor: int) -> bytes:
    position = os.lseek(descriptor, 0, os.SEEK_CUR)
    try:
        os.lseek(descriptor, 0, os.SEEK_SET)
        return os.read(descriptor, 2)
    finally:
        os.lseek(descriptor, position, os.SEEK_SET)


class ProductStateOwner:
    """仅在原上下文内有效的本地Owner；不得序列化、转交另一Root或延长生命周期。

    它代表“本进程正持有这个状态目录的独占锁”这一事实，只能由`product_state_owner`创建。
    需要独占状态目录的代码接收一个Owner并在动手前调用`require`或`require_ready`；上下文
    退出后Owner失效，这两个方法都会拒绝。
    """

    _state_root: Path
    _checkpoint: Callable[[], None]
    _active: bool

    def __init__(self) -> None:
        raise TypeError("ProductStateOwner必须由product_state_owner上下文创建")

    @classmethod
    def _from_context(cls, state_root: Path, checkpoint: Callable[[], None]) -> ProductStateOwner:
        owner = object.__new__(cls)
        owner._state_root = state_root
        owner._checkpoint = checkpoint
        owner._active = True
        return owner

    @property
    def state_root(self) -> Path:
        """返回取得锁时固定的根地址；不是待恢复目录当前inode的身份声明。"""
        return self._state_root

    def require(self, state_root: Path) -> None:
        """进入受管子生命周期前复核原地址、锁句柄和私有目录，不重入OS锁。

        Args:
            state_root: 调用方准备操作的状态目录，必须就是取得锁时的那个地址。

        Raises:
            KernelError: `product_state_owner_invalid`，Owner已失效、地址不是原地址，或
                锁文件与锚点目录的身份、权限发生了变化。
        """
        if not self._active:
            raise KernelError("product_state_owner_invalid", "产品状态Owner已失效")
        candidate = Path(os.path.abspath(state_root))
        try:
            if state_owner_anchor(candidate).name != state_owner_anchor(self.state_root).name or (
                not candidate.parent.samefile(self.state_root.parent)
            ):
                raise OSError
            self._checkpoint()
        except (OSError, KernelError, ValueError):
            raise KernelError("product_state_owner_invalid", "产品状态Owner身份无效") from None

    def require_ready(self, state_root: Path) -> None:
        """恢复意图未结算时禁止初始化Root/Key/Store；恢复命令只借用原require。

        在`require`之上再要求没有未决的整体恢复（锚点里不存在`restore-active.json`）。

        Raises:
            KernelError: `product_state_owner_invalid`，同`require`；
                `product_state_restore_pending`，存在未决恢复，须先完成或回退。
        """
        self.require(state_root)
        if os.path.lexists(state_owner_anchor(self.state_root) / "restore-active.json"):
            raise KernelError(
                "product_state_restore_pending", "产品状态存在未决恢复，请先明确完成或回退"
            )


@contextmanager
def product_state_owner(state_root: Path) -> Iterator[ProductStateOwner]:
    """非阻塞持有根外互斥；不创建状态Root、不删除锁文件，退出时由OS释放。

    在上下文内，本进程是`state_root`唯一的持有者。锁文件位于`state_owner_anchor`给出的
    锚点目录里，内容固定为一个零字节；锚点目录与锁文件在首次使用时创建，之后保留。

    Args:
        state_root: 产品状态目录，可以尚不存在。

    Yields:
        只在上下文内有效的Owner。

    Raises:
        KernelError: `product_state_busy`，另一个进程正持有这把锁（不等待）；
            `product_state_owner_unavailable`，路径、父目录、锚点或锁文件不符合私有与
            身份要求，或平台不受支持。
    """
    with ExitStack() as resources:
        try:
            root = _state_address(state_root)
            if os.name == "posix":
                from harnessix.product_config.state_owner.posix import open_state_owner
            elif os.name == "nt":
                from harnessix.product_config.state_owner.windows import open_state_owner
            else:
                raise OSError
            descriptor, verify_files = resources.enter_context(
                open_state_owner(root, state_owner_anchor(root))
            )
            acquire_exclusive_file_lock(descriptor)
            if os.fstat(descriptor).st_size == 0:
                if os.write(descriptor, b"\0") != 1:
                    raise OSError
                os.fsync(descriptor)
            if _lock_body(descriptor) != b"\0":
                raise OSError
            identity = _lock_identity(descriptor)
            verify_files()
        except BlockingIOError:
            raise KernelError("product_state_busy", "产品状态已有活跃宿主") from None
        except KernelError as error:
            if error.code == "publication_key_busy":
                raise KernelError("product_state_busy", "产品状态已有活跃宿主") from None
            raise KernelError("product_state_owner_unavailable", "产品状态宿主锁不可用") from None
        except (OSError, RuntimeError, ValueError):
            raise KernelError("product_state_owner_unavailable", "产品状态宿主锁不可用") from None

        def checkpoint() -> None:
            verify_files()
            if _lock_identity(descriptor) != identity or _lock_body(descriptor) != b"\0":
                raise OSError

        owner = ProductStateOwner._from_context(root, checkpoint)
        try:
            yield owner
        finally:
            # 先撤销借用资格，再由ExitStack关闭原锁及目录句柄。
            owner._active = False
