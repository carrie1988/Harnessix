"""Agent Server启动期间收到SIGTERM时先取消启动、结束已启动的MCP Server，再按SIGTERM退出。

MCP SDK在POSIX上把每个MCP Server放进独立的进程会话启动，只有SDK正常收尾时才结束它。客户端在
启动途中退出时（关闭stdin，等10秒，再发SIGTERM），Agent Server还没有开始读输入；SIGTERM的默认
处理直接结束进程，SDK来不及收尾，不读输入的Server会一直留着。所以只在启动期间改为取消启动：
各组件按相反顺序收尾，SDK结束已启动的Server，然后进程仍以SIGTERM结束，退出状态与以前相同。
开始服务前恢复默认处理，服务期间的行为不变。Windows上SDK把Server放进Job Object，Agent Server
结束时它们随之结束，这里什么也不做。
"""

from __future__ import annotations

import asyncio
import os
import signal
from typing import NoReturn


def cancel_startup_on_terminate() -> None:
    """在进程入口的主任务里调用：此后收到SIGTERM时取消这个任务。Windows上什么也不做。"""
    task = asyncio.current_task()
    if os.name != "nt" and task is not None:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)


def restore_default_terminate() -> None:
    """开始服务前调用：撤销`cancel_startup_on_terminate`的登记，SIGTERM恢复为直接结束进程。

    没有登记过时（例如测试在同一进程里运行服务）什么也不做。
    """
    if os.name != "nt":
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)


def exit_as_terminated() -> NoReturn:
    """启动被SIGTERM取消、各组件收尾之后调用：以收到SIGTERM的方式结束进程，退出状态与以前相同。"""
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTERM)
    # 默认处理会立即结束进程；万一没有结束，按Shell的惯例以128+信号值退出。
    raise SystemExit(128 + signal.SIGTERM)
