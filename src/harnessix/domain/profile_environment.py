"""执行配置中环境变量与路径的规则。"""

import posixpath
import re

# 环境变量最多几项。
_MAX_VARIABLES = 32
# 一个环境变量的值最多多少字节。
_MAX_VALUE_BYTES = 1024
# 环境变量名称的写法，最长 128 个字符。
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# 不能由执行配置设置的代理变量，不区分大小写。
_PROXIES = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "FTP_PROXY"})
# 沙箱自己设置的变量：命令的用户目录、临时目录与各种工具的缓存目录。
_MANAGED = frozenset(
    {
        *("HOME", "TMPDIR", "TMP", "TEMP", "PIP_CACHE_DIR", "UV_CACHE_DIR"),
        *("npm_config_cache", "YARN_CACHE_FOLDER", "GOCACHE"),
    }
)
# 本机路径的字节数上限，与 Linux 的 PATH_MAX 相同。
_MAX_PATH_BYTES = 4096
# 容器内路径的字符数上限。
_MAX_CONTAINER_PATH_CHARS = 256
# 容器内路径每一段的写法，不能是 `.` 或 `..`。
_CONTAINER_SEGMENT = re.compile(r"(?!\.{1,2}$)[A-Za-z0-9._-]{1,64}")
# 容器中由宿主挂载或由内核提供的目录，工作区不能放在其中。
_CONTAINER_RESERVED = ("/tmp", "/harnessix", "/proc", "/sys", "/dev")


def environment_problem(variables: tuple[tuple[str, str], ...]) -> str | None:
    """检查环境变量：按名称排列、没有重复、名称可以设置、值是单行文本。

    Args:
        variables: 名称与值。

    Returns:
        第一处问题的说明；没有问题时为 None。
    """
    names = [name for name, _ in variables]
    if len(names) > _MAX_VARIABLES or names != sorted(set(names)):
        return "容器环境预设必须按名称排序、唯一且不超过32项"
    for name, value in variables:
        upper = name.upper()
        if not _NAME.fullmatch(name) or upper in _PROXIES or upper.startswith("HARNESSIX_"):
            return "容器环境预设名称无效或为受管保留名称"
        if len(value.encode()) > _MAX_VALUE_BYTES or any(mark in value for mark in "\0\r\n"):
            return "容器环境预设值必须是不超过1024字节的单行文本"
    return None


def sandbox_environment_problem(name: str) -> str | None:
    """检查一个环境变量是否由沙箱自己设置。

    Args:
        name: 名称。

    Returns:
        问题的说明；没有问题时为 None。
    """
    if name in _MANAGED or name.upper().startswith("XDG_"):
        return "环境预设不能覆盖由Harnessix管理的HOME、临时目录或缓存变量"
    return None


def absolute_path_problem(path: str) -> str | None:
    """检查路径是否是写法唯一的绝对路径：没有 `..`、重复或结尾的斜杠。

    Args:
        path: 路径。

    Returns:
        问题的说明；没有问题时为 None。
    """
    plain = path.startswith("/") and not path.startswith("//") and posixpath.normpath(path) == path
    short = len(path.encode("utf-8", "surrogatepass")) <= _MAX_PATH_BYTES
    if plain and short and not any(mark in path for mark in "\0\r\n"):
        return None
    return "路径必须是规范的绝对路径"


def container_workspace_path_problem(path: str) -> str | None:
    """检查工作区在容器中的位置。

    Args:
        path: 容器中的路径。

    Returns:
        问题的说明；没有问题时为 None。
    """
    first, *segments = path.split("/")
    named = all(_CONTAINER_SEGMENT.fullmatch(segment) for segment in segments)
    if first or not segments or not named or len(path) > _MAX_CONTAINER_PATH_CHARS:
        return "容器工作区路径必须是规范的绝对路径"
    if any(path == root or path.startswith(f"{root}/") for root in _CONTAINER_RESERVED):
        return "容器工作区路径不能位于受管或系统保留目录"
    return None
