"""本机SQLite状态库的连接入口：全部Store共用的连接设置、目录准备与存储版本核对。"""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

import pytest

from harnessix.domain.errors import KernelError
from harnessix.sqlite_database import (
    SESSION_LOCK_WAIT_MILLISECONDS,
    STORE_LOCK_WAIT_SECONDS,
    ensure_schema_version,
    inspection_database,
    open_private_database,
    prepare_private_parent,
    readonly_database,
)


def _pragma(database: sqlite3.Connection, name: str) -> object:
    return database.execute(f"PRAGMA {name}").fetchone()[0]


def test_private_database_applies_the_shared_connection_settings(tmp_path: Path) -> None:
    path = tmp_path / "state" / "store.db"
    prepare_private_parent(path)
    database = open_private_database(path)
    try:
        assert _pragma(database, "busy_timeout") == int(STORE_LOCK_WAIT_SECONDS * 1000) == 5000
        assert _pragma(database, "foreign_keys") == 1
        assert _pragma(database, "journal_mode") == "wal"
        assert _pragma(database, "synchronous") == 2  # FULL
        # 自动提交模式：事务只在Store显式BEGIN时开始。
        assert database.isolation_level is None and not database.in_transaction
    finally:
        database.close()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_foreign_keys_can_stay_off_for_a_database_without_them(tmp_path: Path) -> None:
    database = open_private_database(tmp_path / "leases.db", foreign_keys=False)
    try:
        assert _pragma(database, "foreign_keys") == 0
        assert _pragma(database, "journal_mode") == "wal"
    finally:
        database.close()


def test_a_failed_open_does_not_leave_a_connection_behind(tmp_path: Path) -> None:
    directory = tmp_path / "not-a-file.db"
    directory.mkdir()
    with pytest.raises(sqlite3.Error):
        open_private_database(directory)


def test_readonly_connection_sees_committed_rows_and_rejects_writes(tmp_path: Path) -> None:
    path = tmp_path / "store.db"
    writer = open_private_database(path)
    try:
        writer.execute("CREATE TABLE facts (value TEXT NOT NULL) STRICT")
        writer.execute("INSERT INTO facts VALUES ('committed')")
        reader = readonly_database(path)
        try:
            assert reader.execute("SELECT value FROM facts").fetchall() == [("committed",)]
            with pytest.raises(sqlite3.OperationalError):
                reader.execute("INSERT INTO facts VALUES ('denied')")
        finally:
            reader.close()
    finally:
        writer.close()
    with pytest.raises(sqlite3.Error):
        readonly_database(tmp_path / "missing.db")


def test_inspection_of_a_closed_wal_database_creates_no_files(tmp_path: Path) -> None:
    path = tmp_path / "store.db"
    writer = open_private_database(path)
    writer.execute("CREATE TABLE facts (value TEXT NOT NULL) STRICT")
    writer.execute("INSERT INTO facts VALUES ('committed')")
    writer.close()
    before = {item.name: item.read_bytes() for item in tmp_path.iterdir()}
    assert set(before) == {"store.db"}

    reader = inspection_database(path)
    try:
        assert reader.execute("SELECT value FROM facts").fetchall() == [("committed",)]
        with pytest.raises(sqlite3.OperationalError):
            reader.execute("INSERT INTO facts VALUES ('denied')")
    finally:
        reader.close()

    # 关闭的WAL库以immutable方式打开：不创建-wal/-shm，库文件逐字节不变。
    assert {item.name: item.read_bytes() for item in tmp_path.iterdir()} == before


def test_inspection_of_a_database_in_use_sees_its_committed_wal_rows(tmp_path: Path) -> None:
    path = tmp_path / "store.db"
    writer = open_private_database(path)
    try:
        writer.execute("CREATE TABLE facts (value TEXT NOT NULL) STRICT")
        writer.execute("INSERT INTO facts VALUES ('in-wal')")
        database_bytes = path.read_bytes()
        reader = inspection_database(path)
        try:
            assert reader.execute("SELECT value FROM facts").fetchall() == [("in-wal",)]
        finally:
            reader.close()
        assert path.read_bytes() == database_bytes
    finally:
        writer.close()
    with pytest.raises(sqlite3.Error):
        inspection_database(tmp_path / "missing.db")


def test_schema_version_is_written_once_and_checked_on_every_open(tmp_path: Path) -> None:
    mismatch = KernelError("sample_store_version", "示例存储版本不受支持")
    database = open_private_database(tmp_path / "store.db")
    try:
        first = ensure_schema_version(
            database, metadata_table="sample_metadata", current="2", mismatch=mismatch
        )
        again = ensure_schema_version(
            database, metadata_table="sample_metadata", current="2", mismatch=mismatch
        )
        assert first is None and again == "2"

        # 旧版本只有在显式接受时才能打开，返回值是库里原有的版本，供调用方决定是否升级。
        older = ensure_schema_version(
            database,
            metadata_table="sample_metadata",
            current="3",
            accepted={"2"},
            mismatch=mismatch,
        )
        assert older == "2"
        with pytest.raises(KernelError) as error:
            ensure_schema_version(
                database, metadata_table="sample_metadata", current="3", mismatch=mismatch
            )
        assert error.value is mismatch
        # 不接受的版本不会被改写。
        assert database.execute("SELECT value FROM sample_metadata").fetchall() == [("2",)]

        with pytest.raises(ValueError):
            ensure_schema_version(
                database, metadata_table="sample; DROP TABLE x", current="1", mismatch=mismatch
            )
    finally:
        database.close()


def test_session_database_connections_wait_longer_than_other_stores() -> None:
    assert SESSION_LOCK_WAIT_MILLISECONDS == 60_000
    assert SESSION_LOCK_WAIT_MILLISECONDS > STORE_LOCK_WAIT_SECONDS * 1000
