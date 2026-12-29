"""文件工具使用的路径写法。

deepagents 的文件工具拒绝以盘符开头的路径，因此 Windows 上的 `C:\\a.txt` 写成 `/C:/a.txt` 交给它，
它再交给 `Machine` 时换回来。其他系统的路径不受影响。
"""

import re
from pathlib import PurePath

# 盘符开头的路径。
_DRIVE = re.compile(r"[A-Za-z]:")
# 上面的路径交给文件工具时的写法。
_SLASH_DRIVE = re.compile(r"/[A-Za-z]:[/\\]")


def to_tool_path(path: PurePath) -> str:
    """得出交给文件工具的写法。

    Args:
        path: 绝对路径。

    Returns:
        以 `/` 开头的路径。
    """
    text = path.as_posix()
    return f"/{text}" if _DRIVE.match(text) else text


def from_tool_path(text: str) -> str:
    """换回系统的写法。

    Args:
        text: 模型或文件工具给出的路径，也可以是相对路径。

    Returns:
        去掉盘符之前斜杠的路径。
    """
    return text[1:] if _SLASH_DRIVE.match(text) else text
