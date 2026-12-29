"""Windows 上的内嵌 PostgreSQL：只监听本机端口，用随机密码登录。

本机的其他用户也能连接这个端口，不能像套接字那样靠目录权限保护，因此需要密码。
"""

import asyncio
import os
import secrets
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

from agentweft.adapters.checkpoint import prepare_checkpoints
from agentweft.storage.migrate import migrate
from agentweft.testing.postgres import OWNER

from harnessix.host.cluster import WorkspacePostgres

# 只监听本机地址。
_HOST = "127.0.0.1"
# 守护进程执行的代码：标准输入关闭后运行参数中的命令。Windows 没有 `sh`。
_GUARD = "import subprocess, sys; sys.stdin.read(); subprocess.run(sys.argv[1:], check=False)"
# Windows 系统账号的安全标识。
_SYSTEM_ACCOUNT = "S-1-5-18"
# 不打开控制台窗口，也收不到终端里的 Ctrl+C。这个常量只在 Windows 上有定义。
_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class WindowsPostgres(WorkspacePostgres):
    """Windows 上一个工作区的数据库。"""

    def __init__(self, state_root: Path) -> None:
        """确定数据的位置，不改动任何文件。

        Args:
            state_root: 工作区的状态目录。
        """
        super().__init__(state_root / "postgres")
        self._password_file = self.root / "password"
        self._port = 0

    def prepare(self) -> None:
        """创建目录与密码，只有当前用户能读取。

        Raises:
            OSError: 不能创建目录，或不能设置它的访问权限。
        """
        self.root.mkdir(exist_ok=True)
        # 每次都设置：从备份恢复的目录沿用上级目录的权限。
        _keep_private(self.root)
        if not self._password_file.exists():
            self._password_file.write_text(secrets.token_hex(32), encoding="ascii")

    def dsn(self, user: str = OWNER, name: str = "postgres") -> str:
        """生成连接串，数据库启动之后才有效。

        Args:
            user: 登录账号。
            name: 数据库名。

        Returns:
            连接串，含有密码。
        """
        password = self._password_file.read_text(encoding="ascii")
        return (
            f"host={_HOST} port={self._port} user={user} dbname={name}"
            f" password={password} connect_timeout=3"
        )

    def start(self, *options: str) -> None:
        """在一个空闲端口上启动数据库，首次启动时初始化。

        Args:
            options: 追加的 `名称=值` 形式的服务器参数。
        """
        if not self.data.exists():
            # `initdb` 会放弃管理员权限，之后可能无权查看上级目录，因此由这里创建。
            self.data.mkdir()
            self._run(
                "initdb",
                *("-D", str(self.data), "-U", OWNER, "-E", "UTF8", "--no-locale"),
                *("--auth-local=reject", "--auth-host=scram-sha-256"),
                *("--pwfile", str(self._password_file)),
            )
        self._port = _free_port()
        settings = (f"listen_addresses={_HOST}", f"port={self._port}", *options)
        flags = " ".join(f"-c {item}" for item in settings)
        self._pg_ctl("start", "-w", "-l", str(self.root / "postgres.log"), "-o", flags)

    def migrate(self) -> list[str]:
        """执行框架迁移，并创建本地账号。

        框架的实现使用系统默认的事件循环，数据库驱动在 Windows 上不支持它，因此在这里分步执行。

        Returns:
            本次执行的脚本名。
        """
        applied = migrate(self.dsn())
        asyncio.run(prepare_checkpoints(self.dsn()), loop_factory=asyncio.SelectorEventLoop)
        self.create_accounts()
        return applied

    def discard(self) -> None:
        """停止数据库。全部数据都在状态目录中，由调用方删除。"""
        self.stop()

    def guard(self) -> subprocess.Popen[bytes]:
        """启动守护进程，见 `WorkspacePostgres.guard`。

        Returns:
            守护进程。
        """
        return subprocess.Popen(
            [sys.executable, "-I", "-c", _GUARD, *self._stop_command()],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **self._process_options(),
        )

    def _process_options(self) -> dict[str, Any]:
        """得出运行数据库程序时的附加参数。

        Returns:
            传给 `subprocess` 的参数。
        """
        return {"creationflags": _NO_WINDOW}


def _keep_private(directory: Path) -> None:
    """只允许当前用户与系统账号访问一个目录，其中新建的内容沿用。

    不使用管理员组：数据库程序由管理员启动时会放弃这个组的权限，之后读不到自己的数据。

    Args:
        directory: 目录。

    Raises:
        OSError: 不能设置权限。
    """
    # 写出完整路径，避免运行当前目录中的同名程序。
    system = Path(os.environ["SYSTEMROOT"]) / "System32"
    try:
        listing = subprocess.run(
            [system / "whoami.exe", "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            check=True,
            creationflags=_NO_WINDOW,
        )
        user = listing.stdout.strip().rsplit(",", 1)[-1].strip('"')
        grants = [f"*{account}:(OI)(CI)F" for account in (user, _SYSTEM_ACCOUNT)]
        # 先恢复成沿用上级目录的权限，否则有些沿用来的权限没有标记，第二步不会去掉它们。
        for options in (["/reset"], ["/inheritance:r", "/grant:r", *grants]):
            subprocess.run(
                [system / "icacls.exe", directory, *options],
                capture_output=True,
                check=True,
                creationflags=_NO_WINDOW,
            )
    except subprocess.CalledProcessError as error:
        raise OSError(f"不能设置数据库目录的访问权限: {directory}") from error


def _free_port() -> int:
    """找出一个空闲端口。

    Returns:
        端口。
    """
    with socket.socket() as probe:
        probe.bind((_HOST, 0))
        port: int = probe.getsockname()[1]
        return port
