"""内嵌 PostgreSQL 在各系统上相同的部分。"""

import subprocess
import tempfile
from typing import Any

from agentweft.testing.postgres import PG_BIN, LocalPostgres

# 数据库程序报错时，说明中最多保留多少个字符。
_MAX_REASON = 500


class WorkspacePostgres(LocalPostgres):
    """一个工作区的数据库。各系统的子类决定数据放在哪里、怎样连接。"""

    def prepare(self) -> None:
        """创建启动数据库所需的目录。

        Raises:
            OSError: 当前用户不能运行数据库，或不能创建目录。
        """
        raise NotImplementedError

    def discard(self) -> None:
        """停止数据库，并删除状态目录之外的内容。"""
        raise NotImplementedError

    def guard(self) -> subprocess.Popen[bytes]:
        """启动守护进程：标准输入关闭时停止数据库。宿主被强行终止时，系统会关闭它。

        Returns:
            守护进程。
        """
        raise NotImplementedError

    def _process_options(self) -> dict[str, Any]:
        """得出运行数据库程序时的附加参数。

        Returns:
            传给 `subprocess` 的参数。
        """
        return {}

    def _stop_command(self) -> list[str]:
        """得出停止数据库的命令，由守护进程执行。

        Returns:
            程序与参数。
        """
        return [str(PG_BIN / "pg_ctl"), "stop", "-w", "-m", "fast", "-D", str(self.data)]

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
                **self._process_options(),
            )
            if check and done.returncode != 0:
                errors.seek(0)
                reason = errors.read().decode("utf-8", "replace").strip()
                raise RuntimeError(f"{program} 失败，日志在 {self.root}：{reason[:_MAX_REASON]}")
        return done.returncode
