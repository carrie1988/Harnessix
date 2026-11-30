"""按平台证明Process Owner实现与解释器身份。"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.processes.supervision_contracts import ProcessCapabilityProbe
from harnessix.processes.supervision_planner import build_process_capability
from harnessix.processes.windows_conpty import conpty_available


def posix_process_implementation_digest() -> str:
    """绑定POSIX Owner源码、解释器对象和文件身份。

    摘要按列出的源码文件的字节计算，其中任何文件的改动（包括注释）都会改变摘要；Supervisor启动
    进程时要求计划绑定的能力与当前探测结果相同，所以按旧摘要构建的计划此后不能再启动。

    摘要输入：实现标识`harnessix.posix-process-owner/v1`；解释器解析符号链接后的真实路径、
    设备号、inode、大小与修改时间（纳秒）；下面八个源码文件各自的SHA-256。

    Returns:
        上述输入的规范JSON摘要（`canonical_digest`，64 位小写十六进制SHA-256）。

    Raises:
        KernelError: `process_capability_unavailable`，解释器或源码文件无法读取。
    """

    root = Path(__file__).parent
    paths = tuple(
        root / name
        for name in (
            "owner_protocol.py",
            "owner_output.py",
            "owner_receipt.py",
            "owner_standby.py",
            "posix_owner.py",
            "supervision_contracts.py",
            "supervision_planner.py",
            "supervisor.py",
        )
    )
    try:
        executable = Path(sys.executable).resolve(strict=True)
        executable_info = executable.stat()
        payload = {
            "implementation": "harnessix.posix-process-owner/v1",
            "python": {
                "path": str(executable),
                "device": executable_info.st_dev,
                "inode": executable_info.st_ino,
                "size": executable_info.st_size,
                "mtime_ns": executable_info.st_mtime_ns,
            },
            "modules": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths},
        }
    except OSError:
        raise KernelError("process_capability_unavailable", "POSIX Process实现不可证明") from None
    return canonical_digest(payload)


def probe_posix_process_capability() -> ProcessCapabilityProbe:
    """探测当前宿主是否具备受支持的POSIX Process Owner。

    Returns:
        平台为`posix`、支持PTY、实现摘要取自`posix_process_implementation_digest`的能力描述。

    Raises:
        KernelError: `process_platform_unsupported`，不是POSIX；`process_capability_unavailable`，
            实现无法取证。
    """

    if os.name != "posix":
        raise KernelError("process_platform_unsupported", "POSIX Process能力不可用")
    return build_process_capability(
        platform="posix",
        supports_pty=True,
        implementation_digest=posix_process_implementation_digest(),
    )


def windows_process_implementation_digest() -> str:
    """绑定Windows Owner源码与三个必要可执行文件。

    三个可执行文件是当前解释器和PATH上的`cmd.exe`、`powershell.exe`，各取路径、大小与修改时间。
    源码部分的规则同`posix_process_implementation_digest`。

    Returns:
        实现标识`harnessix.windows-process-owner/v1`、三个可执行文件（解析后的路径到大小与修改
        时间）与九个源码文件SHA-256的规范JSON摘要。

    Raises:
        KernelError: `process_platform_unsupported`，不是Windows；`process_capability_unavailable`，
            某个可执行文件找不到，或文件无法读取。
    """

    if os.name != "nt":
        raise KernelError("process_platform_unsupported", "Windows Process能力不可用")
    root = Path(__file__).parent
    paths = tuple(
        root / name
        for name in (
            "owner_output.py",
            "owner_protocol.py",
            "owner_receipt.py",
            "supervision_contracts.py",
            "supervision_planner.py",
            "supervisor.py",
            "windows_job.py",
            "windows_conpty.py",
            "windows_owner.py",
        )
    )
    executables = (
        Path(sys.executable),
        Path(shutil.which("cmd.exe") or ""),
        Path(shutil.which("powershell.exe") or ""),
    )
    try:
        if any(not path.is_absolute() for path in executables):
            raise OSError
        payload = {
            "implementation": "harnessix.windows-process-owner/v1",
            "executables": {
                str(path.resolve(strict=True)): {
                    "size": path.stat().st_size,
                    "mtime_ns": path.stat().st_mtime_ns,
                }
                for path in executables
            },
            "modules": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths},
        }
    except OSError:
        raise KernelError("process_capability_unavailable", "Windows Process实现不可证明") from None
    return canonical_digest(payload)


def probe_windows_process_capability() -> ProcessCapabilityProbe:
    """探测当前宿主是否具备受支持的Windows Job/ConPTY Owner。

    Returns:
        平台为`windows`的能力描述；`supports_pty`取决于本机是否提供ConPTY接口
        （`conpty_available`），实现摘要取自`windows_process_implementation_digest`。

    Raises:
        KernelError: `process_platform_unsupported`，不是Windows；`process_capability_unavailable`，
            实现无法取证。
    """

    return build_process_capability(
        platform="windows",
        supports_pty=conpty_available(),
        implementation_digest=windows_process_implementation_digest(),
    )
