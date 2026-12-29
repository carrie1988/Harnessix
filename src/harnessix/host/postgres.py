"""内嵌的 PostgreSQL：每个工作区一个，只监听本机套接字，随宿主启动与停止。"""

import asyncio
import hashlib
import os
import pwd
import shutil
import subprocess
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from agentweft.testing.postgres import PG_BIN, LocalPostgres

from harnessix.domain.errors import KernelError

# 只有一个进程使用，因此减少内存与预写日志；不需要复制。
_SETTINGS = (
    *("max_connections=40", "shared_buffers=16MB", "jit=off", "autovacuum_max_workers=1"),
    *("wal_level=minimal", "max_wal_senders=0", "min_wal_size=32MB", "max_wal_size=64MB"),
)
# 以 root 运行时，数据库由这个用户启动：PostgreSQL 拒绝以 root 启动。
_UNPRIVILEGED = "nobody"
# 以 root 运行时存放数据的位置，上面的用户不能进入 root 的用户目录。
_SYSTEM_DATA = Path("/var/lib/harnessix")
# 套接字路径的长度上限，由操作系统规定。
_MAX_SOCKET_PATH = 103
# 数据库程序报错时，说明中最多保留多少个字符。
_MAX_REASON = 500


class EmbeddedPostgres(LocalPostgres):
    """一个工作区的数据库。"""

    def __init__(self, state_root: Path) -> None:
        """确定数据的位置，不改动任何文件。

        Args:
            state_root: 工作区的状态目录。
        """
        self._saved = state_root / "postgres"
        self._as_root = os.name == "posix" and os.getuid() == 0
        if self._as_root:
            # 每份数据各用一个目录，这样恢复备份之后，原来的数据仍然保留。
            fresh = _SYSTEM_DATA / uuid4().hex
            root = self._saved.readlink() if self._saved.is_symlink() else fresh
        else:
            # 套接字路径有长度上限，因此经由一个短路径访问状态目录中的数据。
            name = hashlib.sha256(os.fsencode(state_root)).hexdigest()[:12]
            root = Path.home() / ".harnessix" / "run" / name
        super().__init__(root)

    def prepare(self) -> None:
        """创建数据目录与短路径。

        Raises:
            OSError: 当前用户不能运行数据库，用户目录的路径过长，或不能创建目录。
        """
        try:
            pwd.getpwuid(os.getuid())
        except KeyError:
            raise OSError(
                f"系统用户表中没有当前用户（编号 {os.getuid()}），"
                "请换用已有的用户运行，或在 /etc/passwd 中加入它"
            ) from None
        if len(os.fsencode(self.root / ".s.PGSQL.5432")) > _MAX_SOCKET_PATH:
            raise OSError(f"用户目录的路径过长，无法启动数据库: {self.root}")
        self.root.parent.mkdir(mode=0o755 if self._as_root else 0o700, parents=True, exist_ok=True)
        if not self._as_root:
            self._saved.mkdir(mode=0o700, exist_ok=True)
            _link(self.root, self._saved)
        elif not self._saved.is_symlink():
            self._adopt()

    def _adopt(self) -> None:
        """以 root 运行时，把数据放到数据库用户能进入的位置，并交给该用户。"""
        if self._saved.is_dir():
            # 从备份恢复的数据。
            shutil.move(self._saved, self.root)
        else:
            self.root.mkdir(mode=0o700)
        for directory, _, names in os.walk(self.root):
            for path in (directory, *(os.path.join(directory, name) for name in names)):
                shutil.chown(path, _UNPRIVILEGED, pwd.getpwnam(_UNPRIVILEGED).pw_gid)
        self._saved.symlink_to(self.root)

    def discard(self) -> None:
        """停止数据库，并删除状态目录之外的内容：短路径，或以 root 运行时的数据。"""
        self.stop()
        if self.root.is_symlink():
            self.root.unlink()
        elif self.root.is_dir():
            shutil.rmtree(self.root)

    def guard(self) -> subprocess.Popen[bytes]:
        """启动守护进程：标准输入关闭时停止数据库。宿主被强行终止时，系统会关闭它。

        Returns:
            守护进程。
        """
        stop = (PG_BIN / "pg_ctl", "stop", "-w", "-m", "fast", "-D", self.data)
        return subprocess.Popen(
            ["sh", "-c", 'read -r _; exec "$@"', "sh", *stop],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            # 终端里的 Ctrl+C 会发给同组的全部进程，不能让它先于宿主退出。
            start_new_session=True,
            **self._account(),
        )

    def _account(self) -> dict[str, Any]:
        """得出以哪个用户运行数据库程序。

        Returns:
            传给 `subprocess` 的参数；为空表示当前用户。
        """
        if not self._as_root:
            return {}
        user = pwd.getpwnam(_UNPRIVILEGED)
        return {"user": user.pw_uid, "group": user.pw_gid, "extra_groups": [], "cwd": "/"}

    def _run(self, program: str, *args: str, check: bool = True) -> int:
        """运行一个数据库程序，等待它结束。

        Args:
            program: 程序名称，例如 `initdb`。
            args: 参数。
            check: 失败时是否抛出异常。

        Returns:
            退出码。

        Raises:
            RuntimeError: 程序失败，说明中带有它输出的原因。
        """
        # 写入文件而不是管道：数据库会继承管道，读取时要一直等到它停止。
        with tempfile.TemporaryFile() as errors:
            done = subprocess.run(
                [PG_BIN / program, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=errors,
                check=False,
                **self._account(),
            )
            if check and done.returncode != 0:
                errors.seek(0)
                reason = errors.read().decode("utf-8", "replace").strip()
                raise RuntimeError(f"{program} 失败，日志在 {self.root}：{reason[:_MAX_REASON]}")
        return done.returncode


def _link(path: Path, target: Path) -> None:
    """让一个路径指向目标，已经正确时不改动。

    Args:
        path: 符号链接。
        target: 目标。
    """
    if path.is_symlink() and path.readlink() == target:
        return
    path.unlink(missing_ok=True)
    path.symlink_to(target)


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
    server = EmbeddedPostgres(state_root)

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
