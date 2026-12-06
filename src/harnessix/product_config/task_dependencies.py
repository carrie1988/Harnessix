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
from harnessix.product_config.action_contracts import ProductProcessProfile
from harnessix.trusted_actions.contracts import ActionRoutePlan
from harnessix.workspace.contracts import ResourceAccess

# 外部根位置名到（宿主路径，访问权限）；依赖目录的位置名是deps_<会话标识的32位十六进制>。
DependencyRoots = dict[str, tuple[Path, tuple[ResourceAccess, ...]]]
# 依赖目录作为外部根时声明的访问权限，固定为读、写、执行三项且顺序固定；
# `validate`与`for_route`要求映射或Route里的权限元组与它逐项相等。
_ACCESS: tuple[ResourceAccess, ...] = ("read", "write", "execute")
# 依赖目录外部根的位置名格式：`deps_`加会话标识的 32 位小写十六进制（`UUID.hex`）；
# 第 1 组捕获会话标识，用来还原目录路径。
_LOCATION = re.compile(r"^deps_([0-9a-f]{32})$")
# Profile摘要的格式：64 位小写十六进制（SHA-256），用作依赖目录路径里的一级目录名。
_PROFILE_HASH = re.compile(r"^[0-9a-f]{64}$")
# 隔离标记的文件名；放在deps的父目录里，容器看不到也改不了。
_QUARANTINE = ".quarantined"


def _invalid() -> KernelError:
    """构造本模块统一的“依赖目录身份或权限无效”错误，由调用方抛出。

    Returns:
        错误码为`task_dependencies_invalid`的`KernelError`；不区分具体原因，避免向模型泄露
        宿主目录结构。
    """
    return KernelError("task_dependencies_invalid", "任务依赖目录身份或权限无效")


def _open_directory(path: Path) -> int:
    """从文件系统根开始逐段打开目录，任何一段是符号链接都失败，返回最末一级的描述符。

    后续创建和校验都相对这个已经打开的描述符进行，路径在检查与使用之间被替换成符号链接
    也不会被跟随。

    Args:
        path: 要打开的目录，必须是绝对路径且不含`..`段。

    Returns:
        最末一级目录的只读描述符，由调用方负责关闭。

    Raises:
        KernelError: `task_dependencies_invalid`，路径不是绝对路径或含`..`段。
        OSError: 某一段不存在、不是目录或是符号链接（`O_NOFOLLOW`）时由`os.open`抛出；
            已打开的中间描述符在抛出前关闭。
    """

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
    """要求已打开的目录归当前用户所有，且权限位恰好是给定值。

    Args:
        descriptor: 已打开目录的描述符；本函数不关闭它。
        mode: 期望的权限位，例如私有目录`0o700`、挂载给容器的`deps`目录`0o777`。

    Raises:
        KernelError: `task_dependencies_invalid`，描述符不是目录、属主不是当前用户或权限位
            与`mode`不同。
    """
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

    流程：
    1. `create`为真时以`mode`创建子目录，已存在时不报错也不改动它；
    2. 以`O_NOFOLLOW`相对父目录打开子目录；
    3. 只有本次新建的目录才用`fchmod`校正为`mode`（创建时的权限受umask影响）；
    4. 核对属主与权限位，不符时关闭描述符并抛错。

    Args:
        parent: 父目录的描述符；本函数不关闭它。
        name: 子目录名，单段，不含路径分隔符。
        mode: 子目录应有的权限位。
        create: 为真时子目录不存在则创建；为假时子目录必须已存在。

    Returns:
        子目录的只读描述符，由调用方负责关闭。

    Raises:
        KernelError: `task_dependencies_invalid`，子目录的属主或权限位不符。
        OSError: 子目录不存在（`create`为假时）、是符号链接或无法创建时抛出。
    """
    # 只有本次调用确实新建了目录才为真；已存在的目录不做权限校正。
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

    合规的标记是当前用户所有、权限`0o600`、只有一个硬链接的普通文件；不跟随符号链接。

    Args:
        parent: 依赖目录`deps`的父目录（即Profile摘要那一级）的描述符；本函数不关闭它。
        allow: 为真时已隔离的目录也放行（对账与再次隔离时使用）；为假时有标记即拒绝。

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

        只做核对，不创建任何目录；依赖目录在第一次`for_thread`时才创建。

        Args:
            state_root: 本次启动的私有状态目录，依赖目录建在它下面的`task-dependencies`里；
                必须是绝对路径、归当前用户所有、权限`0o700`。
            workspace_root: 本次启动的工作区根；必须是绝对路径，途中不能有符号链接，且与
                `state_root`互不包含（防止容器经工作区挂载看到或改动依赖目录的私有父目录）。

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
        """返回Profile用作依赖目录一级目录名的摘要，并核对Profile允许持久依赖。

        Args:
            profile: 要使用依赖目录的Process Profile。

        Returns:
            Profile的`profile_sha256`（64 位小写十六进制）。

        Raises:
            KernelError: `task_dependencies_invalid`，Profile没有开启`persistent_dependencies`、
                选择器策略不是`shell_command`，或摘要格式不对。
        """
        if (
            not profile.persistent_dependencies
            or profile.selector_policy != "shell_command"
            or _PROFILE_HASH.fullmatch(profile.profile_sha256) is None
        ):
            raise _invalid()
        return profile.profile_sha256

    def _leaf(self, thread_id: UUID, profile: ProductProcessProfile) -> Path:
        """计算一个会话在一个Profile下的依赖目录路径，不访问文件系统。

        Args:
            thread_id: 会话（Thread）标识。
            profile: 开启了持久依赖的Process Profile。

        Returns:
            `<状态目录>/task-dependencies/<会话标识hex>/<Profile摘要>/deps`。

        Raises:
            KernelError: `task_dependencies_invalid`，`thread_id`不是`UUID`，或Profile不允许
                持久依赖（见`_profile_hash`）。
        """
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

        流程：
        1. 打开状态目录并核对它是`0o700`；
        2. 逐级打开（`create`为真时先创建）`task-dependencies`、会话标识、Profile摘要三级私有
           目录，每级`0o700`；
        3. 检查Profile摘要那一级里的隔离标记；
        4. 打开（或创建）挂载给容器的`deps`并核对权限位为`0o777`；
        5. 交出路径与父目录描述符；退出上下文时按打开的逆序关闭全部描述符。
        任何一步出现`OSError`或`ValueError`，包括上下文体内抛出的这两类异常，都转换成
        `task_dependencies_invalid`。

        Args:
            thread_id: 会话（Thread）标识。
            profile: 开启了持久依赖的Process Profile。
            create: 为真时缺失的各级目录逐级创建；为假时任何一级缺失都失败。
            allow_quarantined: 为真时已隔离的依赖目录也交出；为假时已隔离即拒绝。

        Yields:
            （`deps`目录的绝对路径，Profile摘要那一级目录的描述符）；描述符只在上下文内有效，
            用来相对它读写隔离标记。

        Raises:
            KernelError: `task_dependencies_invalid`，路径、属主、权限或隔离标记不合规，或目录
                不存在（`create`为假时）；`task_dependencies_quarantined`，目录已隔离且
                `allow_quarantined`为假。
        """
        leaf = self._leaf(thread_id, profile)
        # 按打开顺序记录全部描述符，退出时逆序关闭；中途失败也不泄漏。
        descriptors: list[int] = []
        try:
            # 第 1 步：状态目录本身必须是私有的。
            parent = _open_directory(self._state_root)
            descriptors.append(parent)
            _check_directory(parent, 0o700)
            # 第 2 步：三级私有目录，容器看不到也改不了。
            for name in ("task-dependencies", thread_id.hex, self._profile_hash(profile)):
                parent = _child_directory(parent, name, 0o700, create=create)
                descriptors.append(parent)
            # 第 3、4 步：隔离标记在挂载点之外检查，再打开挂载给容器的`deps`。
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
        """从依赖目录外部根的位置名还原会话标识。

        Args:
            location: 外部根位置名，必须恰好是`deps_<32 位小写十六进制>`。

        Returns:
            位置名里编码的会话标识。

        Raises:
            KernelError: `task_dependencies_invalid`，`location`不是`str`或格式不符。
        """
        if type(location) is not str or (match := _LOCATION.fullmatch(location)) is None:
            raise _invalid()
        return UUID(hex=match.group(1))

    def for_thread(self, thread_id: UUID, profile: ProductProcessProfile) -> DependencyRoots:
        """规划一次命令时给出该会话在该Profile下的依赖目录；不存在时创建。

        Args:
            thread_id: 正在规划命令的会话（Thread）标识。
            profile: 开启了持久依赖的Process Profile。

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

        流程：
        1. 映射必须恰好一项，位置名能还原出会话标识；
        2. 值必须是（`str`或`Path`路径，与`_ACCESS`相等的权限元组）；
        3. 不创建地打开该会话与Profile的依赖目录，路径必须与映射里的路径相等。

        Args:
            mapping: 规划Context的`external_roots`，位置名到（宿主路径，访问权限）。
            profile: 本次调用使用的Process Profile。
            allow_quarantined: 为真时接受已隔离的目录（只有对账路径传真）。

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

        Args:
            route: 已批准的Action Route，`execution.workspace.external_roots`里必须恰好有一个
                依赖目录外部根。
            profile: 本次调用使用的Process Profile。
            allow_quarantined: 为真时接受已隔离的目录（对账与隔离时传真）。

        Returns:
            只有一项的映射：Route里的位置名到（重新推导出的依赖目录路径，读写执行权限）。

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

        流程：
        1. 从Route还原依赖目录并核对路径摘要（接受已隔离的目录）；
        2. 在`deps`的父目录里以`O_EXCL`创建`0o600`的空标记文件；文件已存在时只核对它合规，
           然后返回；
        3. 新建的标记先`fsync`文件，再`fsync`父目录，保证进程崩溃后标记仍在磁盘上。

        Args:
            route: 结果不确定的那次调用的Action Route。
            profile: 这次调用使用的Process Profile。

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
