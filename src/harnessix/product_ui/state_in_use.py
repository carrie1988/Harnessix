"""工作区的会话是否正被另一个Harnessix进程使用；`code`、`exec`与`data`在启动服务端之前共用。

会话由运行中的宿主独占（服务端持有状态宿主独占锁，例如仍打开着的`harnessix code`或正在运行的
`harnessix exec`）。此时再启动的服务端取不到锁，启动即退出，用户只看到`server_closed`和
“产品状态已有活跃宿主”，不知道该怎么办（Beta Issue #41；2026-12-07 `code`与`exec`复测）。
"""

from __future__ import annotations

from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.product_state.state_owner.owner import product_state_owner


def state_in_use(runtime: Path) -> bool:
    """试取一次状态宿主独占锁并立即释放，判断会话是否正被另一个进程使用。

    只是提前给出说明：检查之后、服务端取锁之前锁仍可能被占，那时由服务端拒绝。

    Args:
        runtime: 状态目录下的`runtime`子目录；不存在时没有会话可占用。

    Returns:
        锁被另一个进程持有时为True；`runtime`不存在或锁可取得时为False。

    Raises:
        KernelError: 取锁的其他失败（`product_state_owner_unavailable`等），原样抛出。
    """
    if not runtime.is_dir():
        return False
    try:
        with product_state_owner(runtime):
            return False
    except KernelError as error:
        if error.code == "product_state_busy":
            return True
        raise
