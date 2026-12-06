"""产品预检的宿主平台、Workspace、状态目录、TUI与Git检查。"""

from __future__ import annotations

import importlib.util
import os
import stat
from collections.abc import Callable
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.product_config.product_contracts import PreflightPlatform, PreflightStatus
from harnessix.product_runtime.preflight.support import PreflightRecorder
from harnessix.product_runtime.provider_bundle import DependencyFinder
from harnessix.workspace.snapshot import SecureWorkspaceReader

# 绑定工作区并返回其规范根路径的函数；测试用它替换真实的平台端口。
WorkspaceProbe = Callable[[Path, PreflightPlatform], Path]


def default_workspace_probe(path: Path, platform: PreflightPlatform) -> Path:
    """通过平台安全端口绑定工作区，仅返回规范根路径。

    Args:
        path: 用户给出的Workspace路径。
        platform: 产品运行平台，`posix`或`windows`。

    Returns:
        平台端口确认后的Workspace根路径。

    Raises:
        KernelError: 平台端口拒绝绑定该路径（例如路径不存在、是链接或不受支持）。
    """

    with SecureWorkspaceReader(path, platform=platform) as reader:
        return reader.path


def _is_link_or_junction(path: Path) -> bool:
    """判断路径本身是否是符号链接或Windows Junction（不跟随）。

    Args:
        path: 要检查的路径。

    Returns:
        是符号链接或Junction时为真；Python版本没有`is_junction`时只判断符号链接。
    """
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _overlaps(first: Path, second: Path) -> bool:
    """判断两个路径是否相同或互相包含（按字面路径比较，不解析链接）。

    Args:
        first: 第一个路径。
        second: 第二个路径。

    Returns:
        相同、`first`在`second`之内，或`second`在`first`之内时为真。
    """
    return first == second or first.is_relative_to(second) or second.is_relative_to(first)


def _state_layout(path: Path, workspace: Path) -> None:
    """核对状态目录的位置可用；只读检查，不创建目录。

    状态目录与Workspace不能互相包含（按字面路径和解析后的真实路径各比一次）；从它向上
    第一个已存在的祖先必须是真实目录，不是链接或Junction；状态目录自身已存在时，POSIX上
    还必须属于当前用户且权限为0700。

    Args:
        path: 产品状态目录，可以尚不存在。
        workspace: 已绑定的Workspace根路径。

    Raises:
        KernelError: `product_state_overlap`，与Workspace重叠；`product_state_invalid`，
            位置、权限或身份不可用。
    """
    candidate = Path(os.path.abspath(path))
    if _overlaps(candidate, workspace):
        raise KernelError("product_state_overlap", "产品状态目录不能与Workspace互相包含")
    existing, missing = _nearest_existing_ancestor(candidate)
    try:
        existing_stat = existing.lstat()
        if _is_link_or_junction(existing) or not stat.S_ISDIR(existing_stat.st_mode):
            raise OSError
        # 已存在的部分解析成真实路径，再接上尚不存在的各级名字，按真实位置再比一次重叠。
        resolved = existing.resolve(strict=True).joinpath(*reversed(missing))
        if _overlaps(resolved, workspace):
            raise KernelError("product_state_overlap", "产品状态目录不能与Workspace互相包含")
        if not missing and not _is_owner_private_directory(existing_stat):
            raise OSError
    except KernelError:
        raise
    except (OSError, RuntimeError):
        raise KernelError("product_state_invalid", "产品状态目录权限或身份无效") from None


def _nearest_existing_ancestor(candidate: Path) -> tuple[Path, list[str]]:
    """从`candidate`向上找到第一个已存在（或是链接）的路径。

    Args:
        candidate: 状态目录的绝对路径。

    Returns:
        该路径，以及从它往下到`candidate`尚不存在的各级名字（由近到远：第一项是`candidate`自己的
        名字）；`candidate`已存在时第二项为空列表。

    Raises:
        KernelError: `product_state_invalid`，一直到根都不存在。
    """
    current = candidate
    missing: list[str] = []
    while not current.exists() and not _is_link_or_junction(current):
        if current.parent == current:
            raise KernelError("product_state_invalid", "产品状态目录不可用")
        missing.append(current.name)
        current = current.parent
    return current, missing


def _is_owner_private_directory(directory_stat: os.stat_result) -> bool:
    """判断已存在的状态目录是否私有：POSIX上须属于当前用户且权限恰为`0700`；其他平台不检查。

    Args:
        directory_stat: 状态目录的`lstat`结果。

    Returns:
        POSIX上属主是当前用户且权限位恰为`0700`时为真；非POSIX平台总为真。
    """
    if os.name != "posix":
        return True
    return directory_stat.st_uid == os.getuid() and stat.S_IMODE(directory_stat.st_mode) == 0o700


def validate_windows_git(path: Path) -> None:
    """校验Windows上产品能否绑定该git.exe；启动检查与入口的Git探测共用同一校验。

    Args:
        path: git.exe的路径。

    Raises:
        KernelError: 校验不通过（由`validate_windows_git_executable`抛出）。
    """

    from harnessix.workspace.git_windows_binding import validate_windows_git_executable

    validate_windows_git_executable(path)


def _git_binding(path: Path, platform: PreflightPlatform) -> None:
    """核对Git可执行文件可用。

    Windows上校验产品能否绑定该git.exe，并探测进程管控能力；POSIX上只要求解析后是普通文件。

    Args:
        path: 配置的Git可执行文件路径。
        platform: 产品运行平台，`posix`或`windows`。

    Raises:
        KernelError: `product_git_invalid`，POSIX上路径无法解析或不是普通文件；Windows上为
            校验与进程能力探测抛出的错误。
    """
    if platform == "windows":
        from harnessix.processes.supervisor_capabilities import probe_windows_process_capability

        validate_windows_git(path)
        probe_windows_process_capability()
        return
    try:
        executable = path.resolve(strict=True)
        if not stat.S_ISREG(executable.stat().st_mode):
            raise OSError
    except (OSError, RuntimeError):
        raise KernelError("product_git_invalid", "Git可执行文件不可用") from None


def _check_platform(
    platform: PreflightPlatform,
    platform_name: str | None,
    recorder: PreflightRecorder,
) -> None:
    """登记平台读取端口检查：Windows直接通过，POSIX要求宿主具备`O_NOFOLLOW`。

    显式给出平台名时（测试注入）不看宿主能力。

    Args:
        platform: 产品运行平台，`posix`或`windows`。
        platform_name: 显式给出的平台名；None表示按宿主判断。
        recorder: 登记检查结果的记录器。
    """
    began = recorder.started()
    ready = platform == "windows" or (os.name == "posix" and hasattr(os, "O_NOFOLLOW"))
    if platform_name is not None:
        ready = platform in {"windows", "posix"}
    recorder.record(
        "product_platform_read_port",
        "platform",
        "required",
        "passed" if ready else "failed",
        "product_platform_read_port_ready" if ready else "product_tools_platform_unsupported",
        None if ready else "use_supported_platform",
        began,
    )


def _check_workspace(
    workspace: Path,
    config_path: Path,
    config_loaded: bool,
    action_config_path: Path | None,
    action_config_loaded: bool,
    platform: PreflightPlatform,
    probe: WorkspaceProbe,
    recorder: PreflightRecorder,
) -> Path | None:
    """绑定Workspace并登记结果；已加载的配置文件与Action配置文件不能位于Workspace内。

    Returns:
        已绑定的Workspace根路径，供状态目录检查使用；绑定本身失败时为None。配置文件位置
        不合格时检查记为失败，但仍返回根路径。

    Args:
        workspace: 用户给出的Workspace路径。
        config_path: 产品配置文件路径。
        config_loaded: 配置文件是否已成功读取；为假时不检查它的位置。
        action_config_path: Action配置文件路径；None表示没有。
        action_config_loaded: Action配置文件是否已成功加载；为假时不检查它的位置。
        platform: 产品运行平台，`posix`或`windows`。
        probe: 绑定Workspace的函数。
        recorder: 登记检查结果的记录器。
    """
    began = recorder.started()
    root: Path | None = None
    try:
        root = probe(workspace, platform)
        if config_loaded and config_path.resolve(strict=True).is_relative_to(root):
            raise KernelError("product_config_overlap", "产品配置文件不能位于Workspace内")
        if (
            action_config_loaded
            and action_config_path is not None
            and action_config_path.resolve(strict=True).is_relative_to(root)
        ):
            raise KernelError(
                "product_action_config_overlap", "Product Action配置文件不能位于Workspace内"
            )
        recorder.record(
            "product_workspace_binding",
            "workspace",
            "required",
            "passed",
            "product_workspace_ready",
            None,
            began,
        )
        return root
    except KernelError as error:
        recorder.record(
            "product_workspace_binding",
            "workspace",
            "required",
            "failed",
            error.code,
            "inspect_workspace",
            began,
        )
    except Exception:
        recorder.record(
            "product_workspace_binding",
            "workspace",
            "required",
            "failed",
            "product_internal_failure",
            "inspect_workspace",
            began,
        )
    return root


def _check_state(path: Path, workspace: Path | None, recorder: PreflightRecorder) -> None:
    """登记状态目录布局检查；Workspace没有绑定成功时记为跳过。

    Args:
        path: 产品状态目录。
        workspace: 已绑定的Workspace根路径；None表示绑定失败。
        recorder: 登记检查结果的记录器。
    """
    began = recorder.started()
    if workspace is None:
        recorder.record(
            "product_state_layout",
            "state",
            "required",
            "skipped",
            "product_workspace_prerequisite_failed",
            "choose_state_directory",
            began,
        )
        return
    try:
        _state_layout(path, workspace)
        recorder.record(
            "product_state_layout",
            "state",
            "required",
            "passed",
            "product_state_layout_ready",
            None,
            began,
        )
    except KernelError as error:
        recorder.record(
            "product_state_layout",
            "state",
            "required",
            "failed",
            error.code,
            "choose_state_directory",
            began,
        )
    except Exception:
        recorder.record(
            "product_state_layout",
            "state",
            "required",
            "failed",
            "product_internal_failure",
            "choose_state_directory",
            began,
        )


def _check_tui(
    required: bool,
    dependency_finder: DependencyFinder,
    recorder: PreflightRecorder,
) -> None:
    """登记TUI依赖（textual）检查；`required`为False时，缺失只记为跳过的建议项。

    Args:
        required: 本次运行是否需要终端界面。
        dependency_finder: 查找模块的函数，签名同`importlib.util.find_spec`。
        recorder: 登记检查结果的记录器。
    """
    began = recorder.started()
    code = "product_tui_dependency_ready"
    try:
        present = dependency_finder("textual") is not None
        if not present:
            code = "tui_dependency_missing"
    except (ImportError, AttributeError, ValueError):
        present, code = False, "tui_dependency_missing"
    except Exception:
        present, code = False, "product_internal_failure"
    status: PreflightStatus = "passed" if present else "failed"
    if not required and not present:
        status = "skipped"
    recorder.record(
        "product_tui_dependency",
        "tui",
        "required" if required else "advisory",
        status,
        code,
        None if present else "install_tui_extra",
        began,
    )


def _check_git(
    executable: Path | None,
    platform: PreflightPlatform,
    recorder: PreflightRecorder,
) -> None:
    """登记Git绑定检查；没有配置Git时记为跳过的建议项，配置了就是必备项。

    Args:
        executable: 配置的Git可执行文件；None表示没有配置。
        platform: 产品运行平台，`posix`或`windows`。
        recorder: 登记检查结果的记录器。
    """
    began = recorder.started()
    if executable is None:
        recorder.record(
            "product_git_binding",
            "git",
            "advisory",
            "skipped",
            "product_git_not_configured",
            None,
            began,
        )
        return
    try:
        _git_binding(executable, platform)
        recorder.record(
            "product_git_binding",
            "git",
            "required",
            "passed",
            "product_git_binding_ready",
            None,
            began,
        )
    except KernelError as error:
        recorder.record(
            "product_git_binding",
            "git",
            "required",
            "failed",
            error.code,
            "omit_or_install_git",
            began,
        )
    except Exception:
        recorder.record(
            "product_git_binding",
            "git",
            "required",
            "failed",
            "product_internal_failure",
            "omit_or_install_git",
            began,
        )


def inspect_environment(
    *,
    workspace: Path,
    config_path: Path,
    config_loaded: bool,
    action_config_path: Path | None,
    action_config_loaded: bool,
    state_directory: Path,
    git_executable: Path | None,
    require_tui: bool,
    platform: PreflightPlatform,
    platform_name: str | None,
    workspace_probe: WorkspaceProbe = default_workspace_probe,
    dependency_finder: DependencyFinder = importlib.util.find_spec,
    recorder: PreflightRecorder,
) -> None:
    """执行彼此独立的本地运行环境检查，预期失败只写入事实。

    依次登记：平台读取端口、Workspace绑定（含配置文件不在Workspace内）、状态目录布局
    （Workspace绑定失败时跳过）、TUI依赖、Git绑定。每项的预期失败都记入`recorder`，不抛出。

    Args:
        workspace: 用户给出的Workspace路径。
        config_path: 产品配置文件路径。
        config_loaded: 配置文件是否已成功读取。
        action_config_path: Action配置文件路径；None表示没有。
        action_config_loaded: Action配置文件是否已成功加载。
        state_directory: 产品状态目录。
        git_executable: 配置的Git可执行文件；None表示没有配置。
        require_tui: 本次运行是否需要终端界面。
        platform: 产品运行平台，`posix`或`windows`。
        platform_name: 显式给出的平台名；None表示按宿主判断。
        workspace_probe: 绑定Workspace的函数，测试时替换。
        dependency_finder: 查找模块的函数，测试时替换。
        recorder: 登记检查结果的记录器。
    """

    _check_platform(platform, platform_name, recorder)
    root = _check_workspace(
        workspace,
        config_path,
        config_loaded,
        action_config_path,
        action_config_loaded,
        platform,
        workspace_probe,
        recorder,
    )
    _check_state(state_directory, root, recorder)
    _check_tui(require_tui, dependency_finder, recorder)
    _check_git(git_executable, platform, recorder)
