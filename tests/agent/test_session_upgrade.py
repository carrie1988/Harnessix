from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

import pytest

from harnessix.agent.runtime import AgentRuntime
from harnessix.domain.errors import KernelError
from harnessix.models.scripted import FakeProvider
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import EventDraft, ThreadCreated


@pytest.mark.parametrize("applied", [1, 26, 30, 31])
async def test_partial_migration_set_is_refused_without_upgrading(
    tmp_path: Path, applied: int
) -> None:
    """较早版本只应用了一部分迁移的库不再原地升级：以`schema_too_old`拒绝，库逐字节不变。"""
    store = SQLiteSessionStore(tmp_path / "old.db")
    async with AgentRuntime(store, FakeProvider()) as runtime:
        await runtime.create_thread(str(tmp_path))
    with closing(sqlite3.connect(store.path)) as database, database:
        database.execute("DELETE FROM agent_migrations WHERE version > ?", (applied,))
    before = store.path.read_bytes()

    with pytest.raises(KernelError) as error:
        await store.initialize()

    assert error.value.code == "schema_too_old"
    assert store.path.read_bytes() == before
    with closing(sqlite3.connect(store.path)) as database:
        latest = database.execute("SELECT MAX(version) FROM agent_migrations").fetchone()[0]
    assert latest == applied


async def test_unknown_projection_version_fails_closed(tmp_path: Path) -> None:
    store = SQLiteSessionStore(tmp_path / "s.db")
    async with AgentRuntime(store, FakeProvider()) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
    with sqlite3.connect(store.path) as database:
        assert database.execute("SELECT projection_version FROM agent_threads").fetchone()[0] == 22
        database.execute("UPDATE agent_threads SET projection_version = 23")
    with pytest.raises(KernelError) as error:
        await store.get_thread(thread.thread_id)
    assert error.value.code == "projection_too_new"


async def test_v19_session_appends_v20_without_rewriting_old_event(tmp_path: Path) -> None:
    """保留原回归标识与v19原事件，当前新事件及投影必须准确写为当前v22。"""
    store = SQLiteSessionStore(tmp_path / "v19.db")
    await store.initialize()
    thread_id = UUID("aebf4df1-c012-4c5e-a252-5344a29c8a3f")
    await store.append(
        thread_id,
        [EventDraft(schema_version=19, payload=ThreadCreated(workspace=str(tmp_path)))],
        expected_sequence=0,
    )
    with sqlite3.connect(store.path) as database:
        original = database.execute(
            "SELECT event_json FROM agent_events WHERE thread_id = ? AND sequence = 1",
            (str(thread_id),),
        ).fetchone()[0]
        database.execute(
            "UPDATE agent_threads SET projection_version = 19 WHERE thread_id = ?",
            (str(thread_id),),
        )

    async with AgentRuntime(store, FakeProvider("升级成功")) as runtime:
        completed = await runtime.run_turn(thread_id, "继续任务", request_id="v21")

    assert completed.status == "completed"
    with sqlite3.connect(store.path) as database:
        rows = database.execute(
            "SELECT event_json FROM agent_events WHERE thread_id = ? ORDER BY sequence",
            (str(thread_id),),
        ).fetchall()
        assert rows[0][0] == original
        assert json.loads(rows[0][0])["schema_version"] == 19
        assert all(json.loads(row[0])["schema_version"] == 22 for row in rows[1:])
        assert (
            database.execute(
                "SELECT projection_version FROM agent_threads WHERE thread_id = ?",
                (str(thread_id),),
            ).fetchone()[0]
            == 22
        )


async def test_unknown_migration_v33_fails_closed_without_rewriting_history(tmp_path: Path) -> None:
    store = SQLiteSessionStore(tmp_path / "future-schema.db")
    await store.initialize()
    with closing(sqlite3.connect(store.path)) as database, database:
        assert database.execute(
            "SELECT version FROM agent_migrations ORDER BY version"
        ).fetchall() == [(version,) for version in range(1, 33)]
        database.execute("INSERT INTO agent_migrations VALUES (33, ?)", ("0" * 64,))
        before = database.execute(
            "SELECT version, checksum FROM agent_migrations ORDER BY version"
        ).fetchall()
    with pytest.raises(KernelError) as error:
        await store.initialize()
    assert error.value.code == "schema_too_new"
    with closing(sqlite3.connect(store.path)) as database:
        assert (
            database.execute(
                "SELECT version, checksum FROM agent_migrations ORDER BY version"
            ).fetchall()
            == before
        )


async def test_second_host_cannot_migrate_before_obtaining_owner_lock(tmp_path: Path) -> None:
    store = SQLiteSessionStore(tmp_path / "new" / "s.db")
    async with AgentRuntime(store, FakeProvider()):

        class UnexpectedMigration(SQLiteSessionStore):
            async def initialize(self):
                raise AssertionError("持锁失败的第二宿主不能触发迁移")

        with pytest.raises(KernelError) as error:
            async with AgentRuntime(UnexpectedMigration(store.path), FakeProvider()):
                pass
        assert error.value.code == "runtime_busy"
