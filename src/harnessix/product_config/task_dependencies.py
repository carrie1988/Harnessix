"""宿主持有任务依赖目录；模型只能在固定容器挂载内写入非Secret依赖。

每个（会话，Profile）一棵目录：`<状态目录>/task-dependencies/<会话标识>/<Profile摘要>/deps`。
只有最末的`deps`挂载进容器（`/harnessix/deps`，可读写、跨命令保留），上面几级都是宿主私有的
0700目录。命令结果不确定时在`deps`的父目录里放一个`.quarantined`标记，此后该依赖目录不再复用。
只支持POSIX；路径逐段打开并拒绝符号链接。
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.trusted_actions.contracts import ActionRoutePlan
from harnessix.workspace.contracts import ResourceAccess

from .action_contracts import ProductProcessProfile

# 外部根位置名到（宿主路径，访问权限）；依赖目录的位置名是deps_<会话标识的32位十六进制>。
DependencyRoots = dict[str, tuple[Path, tuple[ResourceAccess, ...]]]
_ACCESS: tuple[ResourceAccess, ...] = ("read", "write", "execute")
_LOCATION = re.compile(r"^deps_([0-9a-f]{32})$")
_PROFILE_HASH = re.compile(r"^[0-9a-f]{64}$")
# 隔离标记的文件名；放在deps的父目录里，容器看不到也改不了。
_QUARANTINE = ".quarantined"


def _invalid() -> KernelError:
    return KernelError("task_dependencies_invalid", "任务依赖目录身份或权限无效")


def _open_directory(path: Path) -> int:
    """逐段拒绝符号链接；后续创建和校验均相对已经打开的目录进行。"""

    if not path.is_absolute() or ".." in path.parts:
        raise _invalid()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _check_directory(descriptor: int, mode: int) -> None:
    """已打开的目录必须归当前用户所有，且权限恰好是给定值。"""
    info = os.fstat(descriptor)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != mode
    ):
        raise _invalid()


def _child_directory(parent: int, name: str, mode: int, *, create: bool) -> int:
    """相对已打开的父目录打开（可选先创建）一个子目录并核对归属与权限，返回它的描述符。

    子目录是符号链接时打开失败；描述符由调用方关闭。
    """
    created = False
    if create:
        try:
            os.mkdir(name, mode, dir_fd=parent)
            created = True
        except FileExistsError:
            pass
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if created:
            # 只校正本次新建目录的umask，不修复任何既有目录。
            os.fchmod(descriptor, mode)
        _check_directory(descriptor, mode)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _check_quarantine(parent: int, *, allow: bool) -> None:
    """检查目录里的隔离标记：没有标记即通过；有标记时须是合规的私有文件，且只在allow时放行。

    Raises:
        KernelError: `task_dependencies_quarantined`，已隔离而调用方不接受隔离；
            `task_dependencies_invalid`，标记文件的类型、归属或权限不对。
    """
    try:
        info = os.stat(_QUARANTINE, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise _invalid()
    if not allow:
        raise KernelError("task_dependencies_quarantined", "任务依赖环境存在未决效果，禁止复用")


class TaskDependencyEnvironments:
    """按可信Thread与Profile隔离持久依赖；私有父目录不挂载给容器。

    实例不持有打开的文件或锁，只记住两个根路径；每次调用都重新逐段打开目录并核对归属与权限，
    因此可以在一次启动内长期持有。目录与隔离标记留在磁盘上，跨启动保留。
    """

    def __init__(self, state_root: Path, workspace_root: Path) -> None:
        """核对状态目录与工作区可以安全地承载依赖目录。

        Raises:
            KernelError: `task_dependencies_invalid`，不是POSIX；路径不是绝对路径或途中有符号
                链接；状态目录不归当前用户或权限不是0700；状态目录与工作区互相包含。
        """
        self._state_root = Path(state_root)
        self._workspace_root = Path(workspace_root)
        try:
            if os.name != "posix":
                raise _invalid()
            for path in (self._state_root, self._workspace_root):
                descriptor = _open_directory(path)
                try:
                    if path == self._state_root:
                        _check_directory(descriptor, 0o700)
                finally:
                    os.close(descriptor)
            if self._state_root.is_relative_to(self._workspace_root) or (
                self._workspace_root.is_relative_to(self._state_root)
            ):
                raise _invalid()
        except (OSError, ValueError):
            raise _invalid() from None

    @staticmethod
    def _profile_hash(profile: ProductProcessProfile) -> str:
        if (
            not profile.persistent_dependencies
            or profile.selector_policy != "shell_command"
            or _PROFILE_HASH.fullmatch(profile.profile_sha256) is None
        ):
            raise _invalid()
        return profile.profile_sha256

    def _leaf(self, thread_id: UUID, profile: ProductProcessProfile) -> Path:
        if not isinstance(thread_id, UUID):
            raise _invalid()
        return (
            self._state_root
            / "task-dependencies"
            / thread_id.hex
            / self._profile_hash(profile)
            / "deps"
        )

    @contextmanager
    def _environment(
        self,
        thread_id: UUID,
        profile: ProductProcessProfile,
        *,
        create: bool,
        allow_quarantined: bool = False,
    ) -> Iterator[tuple[Path, int]]:
        """逐级打开（可选创建）一个会话与Profile的依赖目录，交出（deps路径，其父目录描述符）。

        上下文期间各级目录保持打开，退出时全部关闭。各级私有目录须为0700，`deps`为0777；
        父目录里有隔离标记而`allow_quarantined`为False时拒绝。
        """
        leaf = self._leaf(thread_id, profile)
        descriptors: list[int] = []
        try:
            parent = _open_directory(self._state_root)
            descriptors.append(parent)
            _check_directory(parent, 0o700)
            for name in ("task-dependencies", thread_id.hex, self._profile_hash(profile)):
                parent = _child_directory(parent, name, 0o700, create=create)
                descriptors.append(parent)
            _check_quarantine(parent, allow=allow_quarantined)
            descriptors.append(_child_directory(parent, "deps", 0o777, create=create))
            yield leaf, parent
        except (OSError, ValueError):
            raise _invalid() from None
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    @staticmethod
    def _thread_id(location: str) -> UUID:
        if type(location) is not str or (match := _LOCATION.fullmatch(location)) is None:
            raise _invalid()
        return UUID(hex=match.group(1))

    def for_thread(self, thread_id: UUID, profile: ProductProcessProfile) -> DependencyRoots:
        """规划一次命令时给出该会话在该Profile下的依赖目录；不存在时创建。

        Returns:
            只有一项的映射：位置名`deps_<会话标识>`到（依赖目录路径，读写执行权限）。

        Raises:
            KernelError: `task_dependencies_invalid`，Profile没有开启持久依赖、目录身份或权限不对；
                `task_dependencies_quarantined`，该依赖目录已被隔离。
        """
        with self._environment(thread_id, profile, create=True) as (leaf, _):
            return {f"deps_{thread_id.hex}": (leaf, _ACCESS)}

    def validate(
        self,
        mapping: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]],
        profile: ProductProcessProfile,
        *,
        allow_quarantined: bool = False,
    ) -> None:
        """确认规划Context里的外部根恰好是`for_thread`会给出的那一个依赖目录；不创建目录。

        Raises:
            KernelError: `task_dependencies_invalid`，映射的形状、位置名、路径或权限不符，或目录
                不存在、身份不对；`task_dependencies_quarantined`，目录已隔离且未允许。
        """
        if not isinstance(mapping, Mapping) or len(mapping) != 1:
            raise _invalid()
        location, configured = next(iter(mapping.items()))
        thread_id = self._thread_id(location)
        if type(configured) is not tuple or len(configured) != 2:
            raise _invalid()
        path, access = configured
        if not isinstance(path, (str, Path)) or access != _ACCESS or type(access) is not tuple:
            raise _invalid()
        with self._environment(
            thread_id, profile, create=False, allow_quarantined=allow_quarantined
        ) as (leaf, _):
            if Path(path) != leaf:
                raise _invalid()

    def for_route(
        self,
        route: ActionRoutePlan,
        profile: ProductProcessProfile,
        *,
        allow_quarantined: bool = False,
    ) -> DependencyRoots:
        """执行或对账时，从已批准的Route还原它绑定的依赖目录；不创建目录。

        Route里只记了位置名与路径摘要：这里按位置名重新推导路径，并要求摘要相符。

        Raises:
            KernelError: `task_dependencies_invalid`，Route没有恰好一个依赖目录外部根，或路径
                摘要、目录身份不符；`task_dependencies_quarantined`，目录已隔离且未允许。
        """
        roots = route.execution.workspace.external_roots
        if len(roots) != 1 or roots[0].access != _ACCESS:
            raise _invalid()
        thread_id = self._thread_id(roots[0].location)
        with self._environment(
            thread_id, profile, create=False, allow_quarantined=allow_quarantined
        ) as (leaf, _):
            if roots[0].path_digest != canonical_digest(str(leaf)):
                raise _invalid()
            return {roots[0].location: (leaf, _ACCESS)}

    def quarantine(self, route: ActionRoutePlan, profile: ProductProcessProfile) -> None:
        """把Route绑定的依赖目录标记为隔离并落盘；已隔离时什么都不做（幂等）。

        隔离之后`for_thread`、`validate`与默认的`for_route`都拒绝这个目录；标记不会自动清除。

        Raises:
            KernelError: `task_dependencies_invalid`，Route与依赖目录对不上，或已有标记不合规。
        """
        mapping = self.for_route(route, profile, allow_quarantined=True)
        thread_id = self._thread_id(next(iter(mapping)))
        with self._environment(thread_id, profile, create=False, allow_quarantined=True) as (
            _,
            parent,
        ):
            try:
                descriptor = os.open(
                    _QUARANTINE,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent,
                )
            except FileExistsError:
                _check_quarantine(parent, allow=True)
                return
            try:
                os.fchmod(descriptor, 0o600)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.fsync(parent)
