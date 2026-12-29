"""内嵌的 PostgreSQL：每个工作区一个，随宿主启动与停止。"""

import asyncio
import os
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from harnessix.domain.errors import KernelError
from harnessix.host.cluster import WorkspacePostgres

# 只有一个进程使用，因此减少内存与预写日志；不需要复制。
_SETTINGS = (
    *("max_connections=40", "shared_buffers=16MB", "jit=off", "autovacuum_max_workers=1"),
    *("wal_level=minimal", "max_wal_senders=0", "min_wal_size=32MB", "max_wal_size=64MB"),
)


def workspace_postgres(state_root: Path) -> WorkspacePostgres:
    """取得一个工作区的数据库，不启动它。

    Args:
        state_root: 工作区的状态目录。

    Returns:
        数据库。
    """
    # 两种实现各自导入只在对应系统上存在的模块。
    if os.name == "nt":
        from harnessix.host.windows_postgres import WindowsPostgres

        return WindowsPostgres(state_root)
    from harnessix.host.posix_postgres import PosixPostgres

    return PosixPostgres(state_root)


def run_host[T](main: Coroutine[Any, Any, T]) -> T:
    """运行直接使用数据库的程序。数据库驱动不支持 Windows 默认的事件循环，换用它支持的一种。

    Args:
        main: 主程序。

    Returns:
        主程序的结果。
    """
    factory = asyncio.SelectorEventLoop if os.name == "nt" else None
    return asyncio.run(main, loop_factory=factory)


@asynccontextmanager
async def embedded_postgres(state_root: Path) -> AsyncIterator[str]:
    """启动数据库，退出时停止。

    Args:
        state_root: 工作区的状态目录，调用方已经取得它的独占锁。

    Yields:
        连接串。

    Raises:
        KernelError: 数据库不能启动，说明中有原因。
    """
    server = workspace_postgres(state_root)

    def start() -> None:
        """启动数据库并升级表结构。"""
        try:
            server.prepare()
            # 上一个宿主被强行终止时，它的数据库可能还没有停下。
            server.stop()
            server.start(*_SETTINGS)
        except (OSError, RuntimeError) as error:
            raise KernelError("database_unavailable", f"本机数据库不能启动：{error}") from error
        server.migrate()

    guard = server.guard()
    starting = asyncio.ensure_future(asyncio.to_thread(start))
    try:
        await asyncio.shield(starting)
        yield server.dsn()
    finally:
        # 取消不会中断正在进行的启动，等它结束后再停止，否则数据库会留在后台。
        await asyncio.wait([starting])
        await asyncio.to_thread(guard.communicate)
