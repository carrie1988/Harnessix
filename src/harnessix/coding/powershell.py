"""Windows 上执行一条 PowerShell 命令所需的准备与清理，执行本身由 deepagents 完成。

deepagents 经 `cmd.exe` 启动命令：它会解释 `%` 等字符，命令行的长度也有上限，因此命令写在文件中。
超时或取消时 deepagents 只结束 `cmd.exe`，其余进程由这里结束。
"""

import re
import subprocess
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

import psutil

from harnessix.product_config.native_shells import POWERSHELL_EXIT_TRAILER

# 以带引号的程序开头的命令。PowerShell 把引号中的内容当作文字，要在前面加上 `&` 才会执行它；
# dcode 用这种写法调用 Git 自带的 bash，模型也常这样写。
_QUOTED_PROGRAM = re.compile(r'"[^"\r\n]+\.exe"(?=\s|$)', re.IGNORECASE)


class Script:
    """保存在文件中的一条命令。"""

    def __init__(self, shell: Sequence[str], command: str, folder: Path) -> None:
        """写入命令。

        Args:
            shell: PowerShell 与固定参数，最后一项是先于命令执行的语句。
            command: 命令，可以有多行。
            folder: 存放文件的私有目录。
        """
        if _QUOTED_PROGRAM.match(command):
            command = f"& {command}"
        self._path = folder / f"{uuid4().hex}.txt"
        self._path.write_text(command + POWERSHELL_EXIT_TRAILER, encoding="utf-8")
        *program, preparation = shell
        # PowerShell 的单引号字符串中，单引号写两遍表示它自己。
        literal = str(self._path).replace("'", "''")
        run = f"& ([scriptblock]::Create([IO.File]::ReadAllText('{literal}')))"
        self.line = subprocess.list2cmdline([*program, f"{preparation} {run}"])

    def stop(self) -> None:
        """结束执行这条命令的进程，以及它启动的全部进程。文件名不会重复，用它找出进程。"""
        for process in psutil.process_iter(["cmdline"]):
            if any(self._path.name in part for part in process.info["cmdline"] or ()):
                # 列出进程之后，它们可能已经自行结束。
                with suppress(psutil.Error):
                    for one in (*process.children(recursive=True), process):
                        with suppress(psutil.Error):
                            one.kill()

    def discard(self) -> None:
        """删除文件。"""
        self._path.unlink(missing_ok=True)
