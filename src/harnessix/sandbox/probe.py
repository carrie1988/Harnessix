"""检查本机沙箱能否使用。"""

import ctypes
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from harnessix.sandbox.confinement import SANDBOX_RETRIES, never_started

type SandboxBackend = Literal["seatbelt", "bubblewrap"]

# 一次探测的时限，单位是秒。
_TIMEOUT_S = 10
# 能执行一条命令的最小策略，只用来确认系统允许使用沙箱。
_SEATBELT = (
    *("/usr/bin/sandbox-exec", "-p"),
    "(version 1)(deny default)(allow process-exec)(allow process-fork)(allow file-read*)",
    "/usr/bin/true",
)
# 与实际执行命令时相同的隔离选项，不设置读写范围。
_BUBBLEWRAP = (
    *("bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"),
    *("--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL", "/bin/true"),
)
# 系统禁止普通用户创建命名空间时，bubblewrap 的报错。
_DENIED = re.compile("namespace|uid map|operation not permitted|permission denied", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class SandboxStatus:
    """本机沙箱的状态。

    Attributes:
        backend: 本机使用的沙箱；系统不支持时为 None。
        problem: 不能使用的原因；可以使用时为 None。
    """

    backend: SandboxBackend | None
    problem: str | None = None


def sandbox_status() -> SandboxStatus:
    """在沙箱中执行一条无害的命令，确认能否使用。

    Returns:
        沙箱的状态。
    """
    if sys.platform == "darwin":
        return SandboxStatus("seatbelt", _seatbelt_problem())
    if sys.platform.startswith("linux"):
        return SandboxStatus("bubblewrap", _bubblewrap_problem())
    return SandboxStatus(None, "native_backend_platform_mismatch")


def _seatbelt_problem() -> str | None:
    """找出 macOS 沙箱不能使用的原因。

    Returns:
        原因；可以使用时为 None。
    """
    if not os.access(_SEATBELT[0], os.X_OK):
        return "seatbelt_not_installed"
    if _inside_seatbelt():
        return "seatbelt_nested_unavailable"
    return None if _run(_SEATBELT) == "" else "seatbelt_preflight_failed"


def _inside_seatbelt() -> bool:
    """判断本进程是否已经在沙箱中。macOS 不允许嵌套。

    Returns:
        已经在沙箱中为 True。
    """
    try:
        library = ctypes.CDLL("/usr/lib/system/libsystem_sandbox.dylib")
        return bool(library.sandbox_check(os.getpid(), None, 0))
    except OSError, AttributeError:
        return False


def _bubblewrap_problem() -> str | None:
    """找出 Linux 沙箱不能使用的原因。

    Returns:
        原因；可以使用时为 None。
    """
    if not shutil.which(_BUBBLEWRAP[0]):
        return "bubblewrap_not_installed"
    error = _run(_BUBBLEWRAP)
    for _ in range(SANDBOX_RETRIES):
        if not never_started(error):
            break
        error = _run(_BUBBLEWRAP)
    if error == "":
        return None
    denied = _DENIED.search(error)
    return "bubblewrap_namespaces_denied" if denied else "bubblewrap_preflight_failed"


def _run(command: Sequence[str]) -> str:
    """执行一条命令。

    Args:
        command: 程序与参数。

    Returns:
        错误信息；成功时为空。
    """
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.SubprocessError) as error:
        return str(error) or "failed"
    return "" if done.returncode == 0 else done.stderr or "failed"
