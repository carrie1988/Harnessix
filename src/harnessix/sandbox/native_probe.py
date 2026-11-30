"""原生进程沙箱（ADR 0111）：探测本机后端是否可用并给出原因码。

可执行文件只查固定路径，不按PATH查找；预检真实运行一次与正式执行同类的最小沙箱。
"""

from __future__ import annotations

import ctypes
import os
import platform as host_platform
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from harnessix.sandbox.capabilities import ProbeRunner, executable_identity_digest
from harnessix.sandbox.native_contracts import (
    NATIVE_GUARANTEES,
    HostSandboxProbeV2,
    NativeSandboxBackend,
    NativeSandboxPlatform,
    host_sandbox_probe_v2_digest,
    native_backend_for_platform,
)

# 后端可执行文件只在这些固定位置查找；bubblewrap按顺序取第一个可执行的。
SEATBELT_EXECUTABLE = Path("/usr/bin/sandbox-exec")
BUBBLEWRAP_CANDIDATES = (Path("/usr/bin/bwrap"), Path("/usr/local/bin/bwrap"))
# 每条预检命令的超时；超时按预检失败处理。
_PREFLIGHT_TIMEOUT_SECONDS = 10.0
# 预检用的最小Seatbelt策略：默认拒绝，只放行执行、fork与读文件。
_SEATBELT_PREFLIGHT_POLICY = (
    "(version 1)(deny default)(allow process-exec)(allow process-fork)(allow file-read*)"
)
# 预检用的bubblewrap参数：固定标志与正式执行相同，在只读根文件系统上运行`/bin/true`。
_BUBBLEWRAP_PREFLIGHT = (
    "--ro-bind",
    "/",
    "/",
    "--dev",
    "/dev",
    "--proc",
    "/proc",
    "--unshare-all",
    "--die-with-parent",
    "--new-session",
    "--cap-drop",
    "ALL",
    "--",
    "/bin/true",
)
# bubblewrap在不能创建命名空间时的典型报错（内核禁用、AppArmor限制或容器seccomp）。
_NAMESPACE_DENIED = re.compile(
    r"namespace|uid map|setting up uid|operation not permitted|permission denied",
    re.IGNORECASE,
)
# 判断当前进程是否已在Seatbelt沙箱内的函数；测试用它注入结果。
NestedSandboxCheck = Callable[[], bool]


def native_sandbox_platform() -> NativeSandboxPlatform:
    """按`sys.platform`把当前系统归为`macos`、`linux`或`other`。"""
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return "other"


def seatbelt_already_applied() -> bool:
    """当前进程是否已在Seatbelt沙箱中；Seatbelt不能嵌套，嵌套时sandbox-exec必然失败。"""

    try:
        library = ctypes.CDLL("/usr/lib/system/libsystem_sandbox.dylib")
        check = library.sandbox_check
        check.restype = ctypes.c_int
        check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        return bool(check(os.getpid(), None, 0))
    except (OSError, AttributeError):
        return False


def _run_probe(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """默认的预检执行器：环境只有固定的PATH与`LANG=C`；失败原因按stderr的英文报错归类。"""
    return subprocess.run(
        argv,
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout,
        env={"PATH": "/usr/bin:/bin", "LANG": "C"},
    )


def probe_native_sandbox(
    *,
    platform: NativeSandboxPlatform | None = None,
    runner: ProbeRunner = _run_probe,
    nested: NestedSandboxCheck = seatbelt_already_applied,
    bubblewrap_candidates: Sequence[Path] = BUBBLEWRAP_CANDIDATES,
    seatbelt_executable: Path = SEATBELT_EXECUTABLE,
) -> HostSandboxProbeV2:
    """探测当前平台唯一对应的后端；任何异常都折算为不可用原因码。

    Args:
        platform: 要探测的平台；默认取当前系统。
        runner: 执行预检命令的函数。
        nested: 判断当前进程是否已在Seatbelt沙箱内的函数。
        bubblewrap_candidates: 查找bwrap的固定路径。
        seatbelt_executable: sandbox-exec的路径。后四项供测试替换。

    Returns:
        探测结果。可用时原因码是`verified`；不可用时原因码说明缺了什么：
        `*_not_installed`、`seatbelt_nested_unavailable`、`*_preflight_failed`、
        `bubblewrap_namespaces_denied`或`native_backend_platform_mismatch`。
    """

    kind = native_sandbox_platform() if platform is None else platform
    backend = native_backend_for_platform(kind)
    if backend == "seatbelt":
        return _probe_seatbelt(seatbelt_executable, runner, nested)
    if backend == "bubblewrap":
        return _probe_bubblewrap(bubblewrap_candidates, runner)
    return _result(kind, None, reason="native_backend_platform_mismatch")


def _probe_seatbelt(
    executable: Path, runner: ProbeRunner, nested: NestedSandboxCheck
) -> HostSandboxProbeV2:
    """探测Seatbelt：确认sandbox-exec存在并记下身份，再用最小策略运行`/usr/bin/true`。

    当前进程已在Seatbelt沙箱内时不运行预检，直接报`seatbelt_nested_unavailable`。
    """
    if not (executable.is_file() and os.access(executable, os.X_OK)):
        return _result("macos", "seatbelt", reason="seatbelt_not_installed")
    try:
        identity = executable_identity_digest(executable)
    except (OSError, ValueError):
        return _result("macos", "seatbelt", reason="seatbelt_not_installed")
    version = host_platform.mac_ver()[0] or "unknown"
    identified = {"executable": str(executable), "identity": identity, "version": version}
    if nested():
        return _result("macos", "seatbelt", reason="seatbelt_nested_unavailable", **identified)
    try:
        completed = runner(
            (str(executable), "-p", _SEATBELT_PREFLIGHT_POLICY, "/usr/bin/true"),
            _PREFLIGHT_TIMEOUT_SECONDS,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return _result("macos", "seatbelt", reason="seatbelt_preflight_failed", **identified)
    if completed.returncode != 0:
        return _result("macos", "seatbelt", reason="seatbelt_preflight_failed", **identified)
    return _result("macos", "seatbelt", reason="verified", **identified)


def _probe_bubblewrap(candidates: Sequence[Path], runner: ProbeRunner) -> HostSandboxProbeV2:
    """探测bubblewrap：取第一个可执行的候选，记下解析后文件的身份与版本，再运行一次最小沙箱。

    步骤与各步失败时的原因码：
    1. 在`candidates`里找第一个可执行的普通文件；找不到时为`bubblewrap_not_installed`；
    2. 解析符号链接、记录文件身份、运行`--version`；任一步出错时为`bubblewrap_not_installed`；
    3. 版本文本无效（见`_read_reported_version`）时为`bubblewrap_preflight_failed`，此时还不带身份；
    4. 运行最小沙箱预检；无法运行时为`bubblewrap_preflight_failed`，否则按结果取原因码
       （见`_classify_preflight_result`）。第4步的结论都带上第2步记录的身份与版本。
    """
    executable = next(
        (path for path in candidates if path.is_file() and os.access(path, os.X_OK)), None
    )
    if executable is None:
        return _result("linux", "bubblewrap", reason="bubblewrap_not_installed")
    try:
        resolved = executable.resolve(strict=True)
        identity = executable_identity_digest(resolved)
        version = runner((str(resolved), "--version"), _PREFLIGHT_TIMEOUT_SECONDS)
    except (OSError, ValueError, subprocess.SubprocessError):
        return _result("linux", "bubblewrap", reason="bubblewrap_not_installed")
    text = _read_reported_version(version)
    if text is None:
        return _result("linux", "bubblewrap", reason="bubblewrap_preflight_failed")
    identified = {"executable": str(resolved), "identity": identity, "version": text}
    try:
        completed = runner((str(resolved), *_BUBBLEWRAP_PREFLIGHT), _PREFLIGHT_TIMEOUT_SECONDS)
    except (OSError, ValueError, subprocess.SubprocessError):
        return _result("linux", "bubblewrap", reason="bubblewrap_preflight_failed", **identified)
    return _result(
        "linux", "bubblewrap", reason=_classify_preflight_result(completed), **identified
    )


def _read_reported_version(completed: subprocess.CompletedProcess[str]) -> str | None:
    """取`bwrap --version`报告的版本文本。

    退出码非 0、文本为空、超过 128 个字符或多于一行时返回None；128 个字符与
    `HostSandboxProbeV2.backend_version`字段的长度上限相同。
    """
    text = completed.stdout.strip() if completed.returncode == 0 else ""
    if not text or len(text) > 128 or "\n" in text:
        return None
    return text


def _classify_preflight_result(completed: subprocess.CompletedProcess[str]) -> str:
    """把最小沙箱预检的结果映射成原因码。

    退出码为 0 时是`verified`；否则若stderr匹配`_NAMESPACE_DENIED`（宿主不允许创建用户命名空间）
    则是`bubblewrap_namespaces_denied`，其余失败是`bubblewrap_preflight_failed`。
    """
    if completed.returncode == 0:
        return "verified"
    if _NAMESPACE_DENIED.search(completed.stderr or ""):
        return "bubblewrap_namespaces_denied"
    return "bubblewrap_preflight_failed"


def _result(
    platform: NativeSandboxPlatform,
    backend: NativeSandboxBackend | None,
    *,
    reason: str,
    executable: str | None = None,
    identity: str | None = None,
    version: str | None = None,
) -> HostSandboxProbeV2:
    """组装探测结果并算出摘要；原因码是`verified`时才标记可用并附上该后端的保证清单。"""
    available = reason == "verified"
    candidate = HostSandboxProbeV2.model_construct(
        platform=platform,
        backend=backend,
        available=available,
        executable=executable,
        executable_identity=identity,
        backend_version=version,
        reason_code=reason,
        guarantees=NATIVE_GUARANTEES[backend] if available and backend is not None else (),
        digest="0" * 64,
    )
    return HostSandboxProbeV2(
        **candidate.model_dump(exclude={"digest"}),
        digest=host_sandbox_probe_v2_digest(candidate),
    )
