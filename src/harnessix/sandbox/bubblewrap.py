"""原生进程沙箱（ADR 0111）：把沙箱策略翻译成bubblewrap参数，并准备每条命令的启动现场。

翻译顺序决定覆盖关系：只读根 → 新/dev、/proc → 私有/tmp、/run → 可写目录 → `.git`只读 →
拒读遮盖。后挂载的覆盖先挂载的，因此可写目录内的`.git`与拒读路径始终生效。拒读目录里仍要
只读可见的子目录（工作区的`.harnessix/skills`，ADR 0205）在遮盖之上单独以只读方式挂回。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.sandbox.native_contracts import NativeSandboxPolicy, path_within
from harnessix.sandbox.native_policy import is_workspace_env_file

# 与ProcessSpec.argv的项数上限一致（测试守护两者不漂移）。
PROCESS_ARGV_LIMIT = 128
# 每次都带的隔离标志：隔离全部命名空间（含网络，命令只有私有回环，碰不到宿主服务与外网）、
# 随父进程退出（监管进程终止bwrap时，PID命名空间内的全部后代一并终止）、新会话
# （命令不能向宿主终端注入输入）、去除全部capability。
_FIXED_FLAGS = ("--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL")
# 宿主运行时目录：含Docker、D-Bus、ssh-agent等Unix套接字，换成私有tmpfs。
_HIDDEN_RUNTIME_ROOTS = ("/tmp", "/run", "/var/run")
# 每条Git清单命令的超时；超时或失败时改用目录遍历查找`.env`。
_GIT_TIMEOUT_SECONDS = 10.0
# Git清单输出的字节上限；超过时不能保证找全`.env`，失败关闭。
_GIT_OUTPUT_LIMIT_BYTES = 64 * 1024 * 1024
# 非Git工作区的遍历界限：最多深入 8 层目录、累计 5 万个条目；条目超限时失败关闭（拒绝执行），
# 不在没找全`.env`的情况下启动命令。
_WALK_MAX_DEPTH = 8
# 非Git工作区遍历累计条目（目录与文件）的上限：50,000 个。
_WALK_MAX_ENTRIES = 50_000
# 非Git工作区不深入的依赖与构建目录，对应Git工作区“整体被忽略的目录不深入”。
_WALK_SKIPPED_DIRECTORIES = frozenset(
    {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "build", "dist", ".tox"}
)
# 私有缓存目录下那个用来遮盖拒读目录的空目录的名字；权限 0500，每条命令前确认它仍为空。
EMPTY_MASK_DIRECTORY = ".empty"


@dataclass(frozen=True, slots=True)
class BubblewrapMasks:
    """启动前确定的遮盖对象：目录用空只读目录覆盖，文件用/dev/null覆盖。

    由`denied_path_masks`创建，交给`bubblewrap_argv`；不可变。

    Attributes:
        directories: 要用空目录只读覆盖的目录（真实路径），只保留最外层，升序。
        files: 要用`/dev/null`只读覆盖的文件（真实路径），不含已被目录遮盖覆盖的，升序。
        visible: 被遮盖目录里仍以只读方式露出的子目录（真实路径），升序；每一项都是
            `directories`中某个目录的直接子目录，并且是真实存在的目录、路径上没有符号链接。
    """

    directories: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    visible: tuple[str, ...] = ()


def hidden_runtime_roots() -> tuple[str, ...]:
    """返回宿主上真实存在的运行时目录；符号链接（如/var/run→/run）随目标一并隐藏。

    Returns:
        `/tmp`、`/run`、`/var/run`中存在且不是符号链接的目录，按这个顺序。
    """

    return tuple(
        root for root in _HIDDEN_RUNTIME_ROOTS if os.path.isdir(root) and not os.path.islink(root)
    )


def denied_path_masks(policy: NativeSandboxPolicy) -> BubblewrapMasks:
    """计算拒读路径的遮盖对象：只遮盖实际存在的拒读路径；符号链接按真实目标遮盖。

    外层目录的遮盖已隐藏其下全部内容，内层路径不再单独遮盖：否则挂载点在空目录里已不存在，bwrap
    要在只读视图中创建它而启动失败（默认状态目录与其runtime子目录即属此例）。

    策略里的只读可见目录只在满足`_is_revealable`时露出：它是某个被遮盖目录的直接子目录、真实
    存在、路径上没有符号链接。不满足时保持遮盖（例如`.harnessix`或`skills`是符号链接）。

    Args:
        policy: bubblewrap后端的沙箱策略。

    Returns:
        遮盖对象；没有存在的拒读路径时三项都为空。
    """

    directories: set[str] = set()
    files: set[str] = set()
    for candidate in policy.denied_paths:
        if not os.path.lexists(candidate):
            continue
        target = os.path.realpath(candidate)
        if os.path.isdir(target):
            directories.add(target)
        elif os.path.exists(target):
            files.add(target)
    outermost = {item for item in directories if not _inside_any(item, directories - {item})}
    uncovered_files = {item for item in files if not _inside_any(item, outermost)}
    visible = {item for item in policy.read_only_visible_paths if _is_revealable(item, outermost)}
    return BubblewrapMasks(
        tuple(sorted(outermost)), tuple(sorted(uncovered_files)), tuple(sorted(visible))
    )


def _is_revealable(path: str, masked: Iterable[str]) -> bool:
    """判断一个只读可见目录现在能否在遮盖之上露出。

    三个条件都满足才露出：父目录正是某个被遮盖的目录（挂载点建在遮盖用的tmpfs的第一层，不必
    处理多层）；路径解析符号链接后不变（`.harnessix`或`skills`是符号链接时，露出的会是链接目标，
    产品也不采用符号链接的Skill目录）；它是真实存在的目录。

    Args:
        path: 策略里的只读可见目录（规范绝对路径）。
        masked: 被遮盖的目录（真实路径）。

    Returns:
        可以露出时返回真；不存在、是符号链接、或不是被遮盖目录的直接子目录时返回假。
    """
    return (
        os.path.dirname(path) in set(masked)
        and os.path.realpath(path) == path
        and os.path.isdir(path)
    )


def _directory_mask(directory: str, visible: Sequence[str], empty: str) -> list[str]:
    """生成遮盖一个拒读目录的参数；其中有只读可见子目录时把它们挂回。

    没有只读可见子目录时用空目录只读覆盖（`--ro-bind <空目录> <目录>`）。有的时候改用三步：
    `--tmpfs <目录>`换成一个空的内存目录；每个子目录`--ro-bind <子目录> <子目录>`以只读方式挂回
    （源路径取自宿主，不受前一步遮盖影响；挂载点由bwrap在内存目录里创建）；
    `--remount-ro <目录>`把内存目录改为只读，命令不能在里面新建任何东西。结果是目录里只看得到
    这些子目录，其余内容仍然读不到，整个目录不可写。

    Args:
        directory: 要遮盖的拒读目录（真实路径）。
        visible: 全部只读可见目录；只用到父目录是`directory`的那些。
        empty: 遮盖用的空目录。

    Returns:
        按挂载顺序排列的bwrap参数。
    """
    children = [item for item in visible if os.path.dirname(item) == directory]
    if not children:
        return ["--ro-bind", empty, directory]
    arguments = ["--tmpfs", directory]
    for child in children:
        arguments += ["--ro-bind", child, child]
    return [*arguments, "--remount-ro", directory]


def _inside_any(path: str, roots: Iterable[str]) -> bool:
    """判断路径是否等于或位于任一根之下。

    Args:
        path: 规范绝对路径。
        roots: 规范绝对路径的集合。

    Returns:
        至少有一个根包含`path`时返回真。
    """
    return any(path_within(path, root) for root in roots)


def bubblewrap_argv(
    policy: NativeSandboxPolicy,
    *,
    executable: str,
    command: Sequence[str],
    masks: BubblewrapMasks,
    env_files: Sequence[str] = (),
    hidden_roots: Sequence[str] = ("/tmp", "/run"),
) -> tuple[str, ...]:
    """翻译完整argv；超出ProcessSpec项数上限时失败关闭，不截断任何遮盖。

    挂载按以下顺序生成，后挂载的覆盖先挂载的：
    1. 固定隔离标志，整机只读（`--ro-bind / /`）；
    2. 新的`/dev`与`/proc`；
    3. 宿主运行时目录换成私有tmpfs（挡住Docker、D-Bus、ssh-agent等宿主Unix套接字）；
    4. 可写目录以读写方式绑定；
    5. 只读路径（可写目录内的`.git`等）再以只读方式绑定，覆盖第4步；
    6. 拒读目录用空目录、拒读文件用`/dev/null`只读覆盖，覆盖前面所有步骤；拒读目录里有只读
       可见子目录时，把这些子目录以只读方式挂回（见`_directory_mask`）；
    7. 工作区内的`.env`文件用`/dev/null`覆盖；位于第6步已遮盖目录之内的`.env`文件不再覆盖：
       整个目录已换成空目录，文件读不到，而挂载点在只读空目录里不存在，bwrap建不出挂载点就会
       启动失败，沙箱内的每条命令都无法运行。位于只读可见子目录之内的`.env`文件是例外：它们
       重新变得可读，照常用`/dev/null`覆盖；
    8. 工作目录设为工作区，然后是命令。
    项数检查分两次：不算第7步已超限时报`sandbox_policy_too_large`；加上第7步才超限时报
    `workspace_secret_files_unmaskable`，两种情况都不启动命令，不会因截断而漏遮盖。

    Args:
        policy: bubblewrap后端的沙箱策略。
        executable: bwrap的路径。
        command: 沙箱内要执行的命令行；工作目录是策略里的工作区。
        masks: 启动前确定的拒读路径遮盖。
        env_files: 要用`/dev/null`遮盖的工作区`.env`文件（规范绝对路径）；其中位于
            `masks.directories`之内、又不在`masks.visible`之内的文件不生成遮盖，也不计入项数。
        hidden_roots: 换成私有tmpfs的宿主运行时目录。

    Returns:
        完整的argv，至多`PROCESS_ARGV_LIMIT`项。

    Raises:
        KernelError: `sandbox_backend_mismatch`（策略不属于bubblewrap
            后端）；`sandbox_policy_too_large`（不算`.env`遮盖就已超过argv项数上限）；
            `workspace_secret_files_unmaskable`（加上`.env`遮盖后超过上限）。
    """

    if policy.backend != "bubblewrap":
        raise KernelError("sandbox_backend_mismatch", "策略不属于bubblewrap后端")
    # 遮盖拒读目录用的空目录（由`prepare_private_directories`创建并确认为空）。
    empty = os.path.join(policy.private_cache, EMPTY_MASK_DIRECTORY)
    base: list[str] = [executable, *_FIXED_FLAGS, "--ro-bind", "/", "/"]
    base += ["--dev", "/dev", "--proc", "/proc"]
    for root in hidden_roots:
        base += ["--tmpfs", root]
    for root in policy.writable_roots:
        base += ["--bind", root, root]
    for root in policy.read_only_roots:
        base += ["--ro-bind", root, root]
    for directory in masks.directories:
        base += _directory_mask(directory, masks.visible, empty)
    for file in masks.files:
        base += ["--ro-bind", "/dev/null", file]
    tail = ["--chdir", policy.workspace, "--", *command]
    if len(base) + len(tail) > PROCESS_ARGV_LIMIT:
        raise KernelError("sandbox_policy_too_large", "沙箱绑定与遮盖超出进程参数上限")
    env_masks: list[str] = []
    for file in env_files:
        if _inside_any(file, masks.directories) and not _inside_any(file, masks.visible):
            continue
        env_masks += ["--ro-bind", "/dev/null", file]
    if len(base) + len(env_masks) + len(tail) > PROCESS_ARGV_LIMIT:
        raise KernelError("workspace_secret_files_unmaskable", "工作区.env文件过多，超出遮盖容量")
    return (*base, *env_masks, *tail)


def prepare_private_directories(policy: NativeSandboxPolicy) -> None:
    """每条命令前清空私有TMPDIR，并确保私有缓存与空遮盖目录存在。

    流程：
    1. 创建私有缓存目录（权限 0700）与其下的空遮盖目录（权限 0500）；
       空遮盖目录里有任何内容时拒绝，否则遮盖拒读目录的“空目录”会把这些内容暴露在拒读路径的位置上；
    2. 私有临时目录是符号链接时拒绝：删除它会跟随到链接目标以外的目录；
    3. 删除并重建私有临时目录（权限 0700），上一条命令留下的文件不会被下一条命令看到。

    Args:
        policy: 提供私有临时与缓存目录的沙箱策略。

    Raises:
        KernelError: `sandbox_path_invalid`，私有临时目录是符号链接、空遮盖目录里有内容，
            或目录无法创建与清空。
    """

    tmp = Path(policy.private_tmp)
    cache = Path(policy.private_cache)
    try:
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        empty = cache / EMPTY_MASK_DIRECTORY
        empty.mkdir(mode=0o500, exist_ok=True)
        if any(empty.iterdir()):
            raise KernelError("sandbox_path_invalid", "空遮盖目录不为空")
        if tmp.is_symlink():
            raise KernelError("sandbox_path_invalid", "私有临时目录不能是符号链接")
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir(mode=0o700, parents=True)
    except OSError:
        raise KernelError("sandbox_path_invalid", "私有临时或缓存目录无法准备") from None


def workspace_env_files(workspace: Path, *, git: Path | None) -> tuple[str, ...]:
    """查找工作区内需要遮盖的`.env`文件（ADR 0111第2.3节）。

    Git工作区列出已跟踪、未跟踪与被忽略的文件，整体被忽略的目录不深入；
    非Git工作区跳过常见依赖与构建目录、只查8层以内，条目超限时失败关闭。

    Args:
        workspace: 工作区根目录。
        git: Git可执行文件；为None，或Git命令失败、超时时，改用目录遍历。

    Returns:
        需要遮盖的`.env`文件的绝对路径，去重并升序。

    Raises:
        KernelError: `workspace_secret_files_unmaskable`，清单或遍历超出查找上限。
    """

    if git is not None:
        listed = _git_env_files(workspace, git)
        if listed is not None:
            return listed
    return _walk_env_files(workspace)


# 工作区可以是仓库的子目录（如monorepo里的一个服务）。ls-files的路径相对工作区；status的
# porcelain路径总是相对仓库根，因此用`-- .`限定在工作区之内，再去掉工作区在仓库里的前缀。
# 本条命令输出工作区相对仓库根的前缀（以`/`结尾，末尾带换行；仓库根时只有换行）。
_GIT_PREFIX = ("rev-parse", "--show-prefix")
# 判断工作区目录本身是否被外层仓库忽略：退出码0为被忽略，1为没有被忽略。
_GIT_WORKSPACE_IGNORED = ("check-ignore", "-q", ".")
# 已跟踪文件，以及按忽略规则逐个列出的未跟踪/被忽略文件；整体被忽略的目录只列一项、不深入。
_GIT_TRACKED = ("ls-files", "-z", "--cached")
# 工作区内（`-- .`）的未跟踪与被忽略文件，逐个列出；路径相对仓库根，子模块不深入。
_GIT_UNTRACKED_AND_IGNORED = (
    "status",
    "--porcelain=v1",
    "-z",
    "--ignored=matching",
    "--untracked-files=all",
    "--ignore-submodules=all",
    "--",
    ".",
)


def _git_env_files(workspace: Path, git: Path) -> tuple[str, ...] | None:
    """用Git清单找出工作区内的`.env`文件；Git无法给出可靠清单时返回None，由调用方改用遍历。

    Git在不读用户与系统配置、不取可选锁、不提示输入的环境里运行，并关闭fsmonitor：
    `core.fsmonitor`可以让Git在列举时运行配置的程序，因此用`-c`关闭它（见`_git_run`）。

    流程：
    1. `rev-parse --show-prefix`取得工作区在仓库里的相对前缀；工作区是仓库根时输出只有一个换行符；
    2. 工作区是仓库的子目录时，用`check-ignore -q .`确认工作区本身没有被外层仓库忽略。被忽略时
       Git把其下每个子目录都当作整体被忽略的目录、不再逐个列出文件，清单不可靠，返回None；
    3. `ls-files`列出已跟踪文件，路径相对工作区；
    4. `status --ignored=matching -- .`列出工作区内的未跟踪与被忽略文件。porcelain路径总是
       相对仓库根，由`_status_paths`去掉第1步得到的前缀，换算成相对工作区的路径；
    5. 合并两份清单，保留文件名是`.env`或`.env.*`、且在工作区下是普通文件的路径。

    Args:
        workspace: 工作区根目录（绝对路径），可以是某个Git仓库的子目录。
        git: Git可执行文件的路径。

    Returns:
        找到的`.env`文件的绝对路径，去重并升序；任一条Git命令无法运行、超时或退出码非0，或工作区
        被外层仓库忽略时返回`None`。

    Raises:
        KernelError: `workspace_secret_files_unmaskable`，某条Git命令的输出超过
            `_GIT_OUTPUT_LIMIT_BYTES`。
    """
    # 1～2. 工作区前缀；子目录工作区被外层仓库忽略时清单不可靠，交给遍历。
    prefix = _git_output(workspace, git, _GIT_PREFIX)
    if prefix is None or (prefix != b"\n" and _workspace_ignored(workspace, git)):
        return None
    # 3～4. 已跟踪文件与工作区内的未跟踪/被忽略文件。
    tracked = _git_output(workspace, git, _GIT_TRACKED)
    others = _git_output(workspace, git, _GIT_UNTRACKED_AND_IGNORED)
    if tracked is None or others is None:
        return None
    # 5. 合并为工作区下的路径，只留`.env`类普通文件；以`/`结尾的是整体列出的目录，跳过。
    listed = (*tracked.split(b"\0"), *_status_paths(others, prefix.removesuffix(b"\n")))
    paths = {workspace / os.fsdecode(raw) for raw in listed if raw and not raw.endswith(b"/")}
    return tuple(
        sorted(str(path) for path in paths if is_workspace_env_file(path.name) and path.is_file())
    )


def _status_paths(status: bytes, prefix: bytes) -> Iterator[bytes]:
    """从`status --porcelain=v1 -z`输出中取出未跟踪与被忽略条目相对工作区的路径。

    已跟踪文件由`ls-files`覆盖，这里只取`?? `（未跟踪）与`!! `（被忽略）条目。porcelain路径
    相对仓库根，去掉工作区前缀后才相对工作区；不以前缀开头的条目不在工作区内，跳过。

    Args:
        status: `status`命令的原始输出，条目以NUL分隔。
        prefix: 工作区相对仓库根的前缀（`rev-parse --show-prefix`的输出去掉末尾换行），以`/`结尾；
            工作区是仓库根时为空字节串。

    Yields:
        每个未跟踪或被忽略条目相对工作区的路径（字节串），保持输出顺序；整体被忽略的目录以`/`结尾。
    """
    for entry in status.split(b"\0"):
        if entry[:3] in {b"?? ", b"!! "} and entry[3:].startswith(prefix):
            yield entry[3 + len(prefix) :]


def _workspace_ignored(workspace: Path, git: Path) -> bool:
    """判断工作区目录本身（或它的某个上级目录）是否命中外层仓库的忽略规则。

    `check-ignore -q .`的退出码：0表示被忽略，1表示没有被忽略，其他值表示出错。

    Args:
        workspace: 工作区根目录。
        git: Git可执行文件的路径。

    Returns:
        退出码不是1（被忽略、出错、无法运行或超时）时为真，此时调用方改用目录遍历；只有确认没有被
        忽略时为假。

    Raises:
        KernelError: `workspace_secret_files_unmaskable`，命令输出超过`_GIT_OUTPUT_LIMIT_BYTES`。
    """
    completed = _git_run(workspace, git, _GIT_WORKSPACE_IGNORED)
    return completed is None or completed.returncode != 1


def _git_output(workspace: Path, git: Path, arguments: tuple[str, ...]) -> bytes | None:
    """运行一条Git命令，成功时返回它的标准输出。

    Args:
        workspace: 工作区根目录，作为`git -C`的目录。
        git: Git可执行文件的路径。
        arguments: Git子命令及其参数，例如`_GIT_TRACKED`。

    Returns:
        退出码为0时的标准输出（字节串）；无法运行、超时或退出码非0时返回`None`。

    Raises:
        KernelError: `workspace_secret_files_unmaskable`，输出超过`_GIT_OUTPUT_LIMIT_BYTES`。
    """
    completed = _git_run(workspace, git, arguments)
    return completed.stdout if completed is not None and completed.returncode == 0 else None


def _git_run(
    workspace: Path, git: Path, arguments: tuple[str, ...]
) -> subprocess.CompletedProcess[bytes] | None:
    """在受限环境里运行一条Git命令，不检查退出码。

    环境只含Git所在目录与系统默认目录组成的`PATH`、`LANG=C`，不读用户与系统配置
    （`GIT_CONFIG_GLOBAL`指向空设备、`GIT_CONFIG_NOSYSTEM=1`），不取可选锁，不提示输入；
    并以`-c core.fsmonitor=false`禁止Git在列举时运行配置的监控程序。

    Args:
        workspace: 工作区根目录，作为`git -C`的目录。
        git: Git可执行文件的路径。
        arguments: Git子命令及其参数。

    Returns:
        命令的运行结果（退出码与捕获的标准输出、标准错误）；Git无法启动或超过`_GIT_TIMEOUT_SECONDS`
        秒时返回`None`。

    Raises:
        KernelError: `workspace_secret_files_unmaskable`，标准输出超过
            `_GIT_OUTPUT_LIMIT_BYTES`字节。
    """
    argv = (str(git), "-c", "core.fsmonitor=false", "-C", str(workspace), *arguments)
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
            env={
                "PATH": os.pathsep.join((str(git.parent), os.defpath)),
                "LANG": "C",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_TERMINAL_PROMPT": "0",
            },
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if len(completed.stdout) > _GIT_OUTPUT_LIMIT_BYTES:
        raise KernelError("workspace_secret_files_unmaskable", "工作区文件清单超出查找上限")
    return completed


def _walk_env_files(workspace: Path) -> tuple[str, ...]:
    """遍历工作区查找`.env`文件：不跟随符号链接，跳过常见依赖与构建目录，不超过深度界限。

    深度从工作区根算起，第 8 层目录里的文件仍会检查，但不再进入更深的子目录。

    Args:
        workspace: 工作区根目录。

    Returns:
        找到的`.env`文件的绝对路径，去重并升序。

    Raises:
        KernelError: `workspace_secret_files_unmaskable`，累计条目超过`_WALK_MAX_ENTRIES`。
    """
    paths: set[str] = set()
    # 已遍历的条目数（子目录与文件），与`_WALK_MAX_ENTRIES`比较。
    seen = 0
    root_depth = len(workspace.parts)
    for directory, subdirectories, files in os.walk(workspace, followlinks=False):
        current = Path(directory)
        seen += len(subdirectories) + len(files)
        if seen > _WALK_MAX_ENTRIES:
            raise KernelError(
                "workspace_secret_files_unmaskable", "非Git工作区文件过多，无法完成.env查找"
            )
        subdirectories[:] = [
            name for name in subdirectories if name not in _WALK_SKIPPED_DIRECTORIES
        ]
        if len(current.parts) - root_depth >= _WALK_MAX_DEPTH:
            subdirectories[:] = []
        for name in files:
            path = current / name
            if is_workspace_env_file(name) and path.is_file():
                paths.add(str(path))
    return tuple(sorted(paths))
