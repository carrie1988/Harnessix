"""同步SQLite连接只在`harnessix.sqlite_database`里打开；例外逐个登记，清单只减不增。"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src" / "harnessix"
_CONNECT = re.compile(r"\bsqlite3\.connect\(")

# 例外及原因。条目对应的文件不再直接打开连接时，本测试失败，要求把条目删掉。
_ALLOWED = {
    "sqlite_database.py": "连接入口本身",
    "product_config/state_backup/operations.py": "停机备份：源库只读、目标库临时，设置与运行时不同",
    "patches/managed.py": "受管Patch副本自带的账本文件，位于副本目录内，生命周期随副本",
}


def _direct_connections() -> set[str]:
    return {
        path.relative_to(SOURCE).as_posix()
        for path in SOURCE.rglob("*.py")
        if "__pycache__" not in path.parts and _CONNECT.search(path.read_text(encoding="utf-8"))
    }


def test_only_registered_modules_open_sqlite_connections_directly() -> None:
    assert _direct_connections() - set(_ALLOWED) == set()


def test_the_exception_list_has_no_stale_entries() -> None:
    assert set(_ALLOWED) - _direct_connections() == set()


def test_stores_do_not_repeat_connection_settings() -> None:
    repeated = [
        path.relative_to(SOURCE).as_posix()
        for path in SOURCE.rglob("*.py")
        if "__pycache__" not in path.parts
        and path.name != "sqlite_database.py"
        and re.search(r"PRAGMA (busy_timeout = 5000|journal_mode = WAL)", path.read_text("utf-8"))
        # sessions.db的异步连接自行处理WAL切换（ADR 0021）。
        and path.relative_to(SOURCE).as_posix() != "session/sqlite.py"
    ]
    assert repeated == []
