"""Windows Owner的pipe观察支持；二进制读取、进度与启动失败回执保持独立。"""

from __future__ import annotations

import os
import sys

from harnessix.processes.owner_output import (
    launch_failed_output_receipt as launch_failed_output_receipt,
)
from harnessix.processes.owner_output import (
    output_position as output_position,
)


def configure_binary_output_reader(terminal: str, name: str, descriptor: int) -> None:
    """只调整原生pipe的输出FD，避免CRT换行/Ctrl-Z转换，不修改控制或ConPTY。

    只有在Windows上、终端模式为`pipe`、流名为`stdout`或`stderr`时才把描述符设为二进制模式；
    其余情况什么都不做。

    Args:
        terminal: Start帧里的终端模式，`pipe`或`pty`。
        name: 流名，`stdout`、`stderr`或其他（例如`control`）。
        descriptor: 该流读端的CRT文件描述符。
    """
    if sys.platform == "win32" and terminal == "pipe" and name in {"stdout", "stderr"}:
        import msvcrt

        msvcrt.setmode(descriptor, os.O_BINARY)
