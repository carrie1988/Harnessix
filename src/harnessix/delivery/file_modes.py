"""现有文件权限的观察：返回真实普通权限位，特殊位拒绝（ADR 0068第2版）。"""

from __future__ import annotations

import stat

from harnessix.domain.errors import KernelError

# 被拒绝的特殊权限位：setuid（`S_ISUID`）、setgid（`S_ISGID`）与sticky（`S_ISVTX`）。
_SPECIAL_BITS = stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX


def observed_permission_mode(st_mode: int) -> int:
    """返回`st_mode`里的普通权限位（0～0777）；带setuid、setgid或sticky位的文件拒绝。

    setuid、setgid、sticky位会改变执行身份或目录语义，Workspace事务不处理这类文件。

    Args:
        st_mode: `os.stat`/`os.fstat`返回的完整`st_mode`（含文件类型位）。

    Returns:
        普通权限位`stat.S_IMODE(st_mode)`，取值0～0o777，例如0o644、0o664、0o755。

    Raises:
        KernelError: `delivery_metadata_unsupported`，文件带有特殊权限位。
    """
    if st_mode & _SPECIAL_BITS:
        raise KernelError(
            "delivery_metadata_unsupported", "Workspace事务不支持带setuid、setgid或sticky位的文件"
        )
    return stat.S_IMODE(st_mode)
