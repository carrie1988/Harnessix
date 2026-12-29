"""状态目录中的数据能否由当前版本读取。只读取信息，不修改任何文件。"""

from pathlib import Path

from harnessix.domain.errors import KernelError

# 数据由其他版本写入时的错误码。
UNSUPPORTED = "product_state_version_unsupported"
# 早期版本用这个 SQLite 文件保存会话。
_OLDER_SESSIONS = "sessions.db"
# 数据库的主版本，由随产品安装的 PostgreSQL 决定。
_DATABASE_VERSION = "16"


def require_current_state(directory: Path) -> None:
    """要求状态目录中的数据由当前版本写入。

    Args:
        directory: 状态目录，可以不存在。

    Raises:
        KernelError: 数据由其他版本写入，说明中写明如何处理。
    """
    version = directory / "postgres" / "data" / "PG_VERSION"
    if (directory / _OLDER_SESSIONS).is_file():
        store = _OLDER_SESSIONS
    elif version.is_file() and version.read_text().strip() != _DATABASE_VERSION:
        store = "postgres"
    else:
        return
    raise KernelError(
        UNSUPPORTED,
        f"状态目录里的 {store} 由其他版本的 Harnessix 写入，当前版本不能读取，也不能导出它。"
        "需要保留时，请用写入它的版本运行 harnessix data export 导出，"
        "再运行 harnessix data delete 清理；也可以用 --state-directory 改用另一个状态目录",
    )
