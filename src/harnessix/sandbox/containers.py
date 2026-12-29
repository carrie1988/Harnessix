"""查询容器引擎。启动检查也要用到，因此不依赖 Agent 框架。"""

import subprocess

# 引擎的查询与删除命令最多执行多久。
_ENGINE_S = 30


def container_problem(engine: str, image: str) -> str | None:
    """检查容器引擎与镜像能否使用，不会下载镜像。

    Args:
        engine: 引擎的命令行程序。
        image: 镜像。

    Returns:
        原因码；可以使用时为 None。
    """
    try:
        if ask_engine(engine, "version").returncode:
            return "container_unavailable"
        found = ask_engine(engine, "image", "inspect", image)
    except OSError, subprocess.SubprocessError:
        return "container_unavailable"
    return "container_image_unavailable" if found.returncode else None


def ask_engine(engine: str, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    """执行一条查询或删除命令。

    Args:
        engine: 引擎的命令行程序。
        arguments: 引擎的参数。

    Returns:
        执行结果，不检查退出码。
    """
    return subprocess.run([engine, *arguments], capture_output=True, check=False, timeout=_ENGINE_S)
