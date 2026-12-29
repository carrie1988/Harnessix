"""macOS 与 Linux 上的内嵌 PostgreSQL：由套接字目录的权限保护，不需要密码。"""

import hashlib
import os
import pwd
import shutil
import subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

from harnessix.host.cluster import WorkspacePostgres

# 以 root 运行时，数据库由这个用户启动：PostgreSQL 拒绝以 root 启动。
_UNPRIVILEGED = "nobody"
# 以 root 运行时存放数据的位置，上面的用户不能进入 root 的用户目录。
_SYSTEM_DATA = Path("/var/lib/harnessix")
# 套接字路径的长度上限，由操作系统规定。
_MAX_SOCKET_PATH = 103


class PosixPostgres(WorkspacePostgres):
    """macOS 与 Linux 上一个工作区的数据库，只监听本机套接字。"""

    def __init__(self, state_root: Path) -> None:
        """确定数据的位置，不改动任何文件。

        Args:
            state_root: 工作区的状态目录。
        """
        self._saved = state_root / "postgres"
        self._as_root = os.getuid() == 0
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
        return subprocess.Popen(
            ["sh", "-c", 'read -r _; exec "$@"', "sh", *self._stop_command()],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            # 终端里的 Ctrl+C 会发给同组的全部进程，不能让它先于宿主退出。
            start_new_session=True,
            **self._process_options(),
        )

    def _process_options(self) -> dict[str, Any]:
        """得出以哪个用户运行数据库程序。

        Returns:
            传给 `subprocess` 的参数；为空表示当前用户。
        """
        if not self._as_root:
            return {}
        user = pwd.getpwnam(_UNPRIVILEGED)
        return {"user": user.pw_uid, "group": user.pw_gid, "extra_groups": [], "cwd": "/"}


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
