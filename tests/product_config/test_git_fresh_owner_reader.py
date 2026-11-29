"""短只读Owner观察的SQL、初始化失败清理及文件观察门禁。"""

import sqlite3

import pytest

from harnessix.sqlite_database import readonly_database
from harnessix.trusted_actions.store import SQLiteActionAuditStore


@pytest.mark.parametrize("failure_at", [1, 2])
def test_readonly_initialization_failure_closes_new_connection(tmp_path, monkeypatch, failure_at):
    path = tmp_path / "audit.db"
    connect, opened = sqlite3.connect, []

    def failing_connect(*args, **kwargs):
        database = connect(*args, **kwargs)
        opened.append(database)
        calls = 0

        def authorize(action, *_):
            nonlocal calls
            if action == sqlite3.SQLITE_PRAGMA:
                calls += 1
                if calls == failure_at:
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        database.set_authorizer(authorize)
        return database

    with SQLiteActionAuditStore(path):
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", failing_connect)
            with pytest.raises(sqlite3.DatabaseError):
                readonly_database(path)
        assert len(opened) == 1
        with pytest.raises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")
