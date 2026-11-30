"""原生进程沙箱（ADR 0111）：把沙箱策略翻译成bubblewrap参数，并准备每条命令的启动现场。

翻译顺序决定覆盖关系：只读根 → 新/dev、/proc → 私有/tmp、/run → 可写目录 → `.git`只读 →
拒读遮盖。后挂载的覆盖先挂载的，因此可写目录内的`.git`与拒读路径始终生效。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterable, Sequence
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
_GIT_OUTPUT_LIMIT = 64 * 1024 * 1024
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
    """

    directories: tuple[str, ...] = ()
    files: tuple[str, ...] = ()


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

    Args:
        policy: bubblewrap后端的沙箱策略。

    Returns:
        遮盖对象；没有存在的拒读路径时两项都为空。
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
    return BubblewrapMasks(tuple(sorted(outermost)), tuple(sorted(uncovered_files)))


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
    6. 拒读目录用空目录、拒读文件用`/dev/null`只读覆盖，覆盖前面所有步骤；
    7. 工作区内的`.env`文件用`/dev/null`覆盖；
    8. 工作目录设为工作区，然后是命令。
    项数检查分两次：不算第7步已超限时报`sandbox_policy_too_large`；加上第7步才超限时报
    `workspace_secret_files_unmaskable`，两种情况都不启动命令，不会因截断而漏遮盖。

    Args:
        policy: bubblewrap后端的沙箱策略。
        executable: bwrap的路径。
        command: 沙箱内要执行的命令行；工作目录是策略里的工作区。
        masks: 启动前确定的拒读路径遮盖。
        env_files: 要用`/dev/null`遮盖的工作区`.env`文件。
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
        base += ["--ro-bind", empty, directory]
    for file in masks.files:
        base += ["--ro-bind", "/dev/null", file]
    tail = ["--chdir", policy.workspace, "--", *command]
    if len(base) + len(tail) > PROCESS_ARGV_LIMIT:
        raise KernelError("sandbox_policy_too_large", "沙箱绑定与遮盖超出进程参数上限")
    env_masks: list[str] = []
    for file in env_files:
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


# 已跟踪文件，以及按忽略规则逐个列出的未跟踪/被忽略文件；整体被忽略的目录只列一项、不深入。
_GIT_LISTINGS = (
    ("ls-files", "-z", "--cached"),
    (
        "status",
        "--porcelain=v1",
        "-z",
        "--ignored=matching",
        "--untracked-files=all",
        "--ignore-submodules=all",
    ),
)


def _git_env_files(workspace: Path, git: Path) -> tuple[str, ...] | None:
    """用Git清单找出工作区内的`.env`文件；Git命令失败或超时时返回None，由调用方改用遍历。

    Git在不读用户与系统配置、不取可选锁、不提示输入的环境里运行，并关闭fsmonitor：
    `core.fsmonitor`可以让Git在列举时运行配置的程序，因此用`-c`关闭它，并且不读用户与系统配置。

    流程：依次运行`ls-files`（已跟踪文件）与`status --ignored=matching`（未跟踪与被忽略文件），
    从输出里取出文件名是`.env`或`.env.*`、且在工作区下是普通文件的路径。

    Args:
        workspace: 工作区根目录。
        git: Git可执行文件的路径。

    Returns:
        找到的`.env`文件的绝对路径，去重并升序；任一条Git命令无法运行、超时或退出码非
        0 时返回`None`。

    Raises:
        KernelError: `workspace_secret_files_unmaskable`，某条清单的输出超过`_GIT_OUTPUT_LIMIT`。
    """
    paths: set[str] = set()
    for listing in _GIT_LISTINGS:
        argv = (str(git), "-c", "core.fsmonitor=false", "-C", str(workspace), *listing)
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
        if completed.returncode != 0:
            return None
        if len(completed.stdout) > _GIT_OUTPUT_LIMIT:
            raise KernelError("workspace_secret_files_unmaskable", "工作区文件清单超出查找上限")
        for raw in completed.stdout.split(b"\0"):
            if listing[0] == "status":
                # 只取未跟踪（??）与被忽略（!!）条目；已跟踪文件由ls-files覆盖。
                if raw[:3] not in {b"?? ", b"!! "}:
                    continue
                raw = raw[3:]
            if not raw or raw.endswith(b"/"):
                continue
            path = workspace / os.fsdecode(raw)
            if is_workspace_env_file(path.name) and path.is_file():
                paths.add(str(path))
    return tuple(sorted(paths))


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
