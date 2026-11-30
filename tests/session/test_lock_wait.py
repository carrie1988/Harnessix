"""sessions.db的等锁上限：同库的每个连接用同一个值，Turn等得过一次慢提交（ADR 0183）。"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

import pytest

from harnessix.agent.runtime import AgentRuntime
from harnessix.domain.errors import KernelError
from harnessix.models.scripted import FakeProvider
from harnessix.protocol.requests import SQLiteProtocolRequestStore
from harnessix.session import sqlite as session_sqlite
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import TurnStatus


def _write_lock(path: Path) -> sqlite3.Connection:
    """另一个连接占住写锁，相当于一次还没结束的提交；调用方ROLLBACK后释放。"""
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    return holder


async def test_every_connection_to_the_session_database_uses_the_shared_lock_wait(
    tmp_path: Path,
) -> None:
    assert session_sqlite.SESSION_LOCK_WAIT_MILLISECONDS == 60_000
    store = SQLiteSessionStore(tmp_path / "s.db")
    await store.initialize()
    requests = SQLiteProtocolRequestStore(store.path)
    waits = []
    for connection in (
        store._connection(),
        store._connection(read_only=True),
        requests._connection(),
    ):
        async with connection as database:
            cursor = await database.execute("PRAGMA busy_timeout")
            row = await cursor.fetchone()
            assert row is not None
            waits.append(row[0])
    assert waits == [session_sqlite.SESSION_LOCK_WAIT_MILLISECONDS] * 3


async def test_a_turn_and_a_protocol_command_wait_for_a_slow_commit(tmp_path: Path) -> None:
    store = SQLiteSessionStore(tmp_path / "s.db")
    async with AgentRuntime(store, FakeProvider()) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        requests = SQLiteProtocolRequestStore(store.path)
        holder = _write_lock(store.path)
        asyncio.get_running_loop().call_later(0.8, holder.execute, "ROLLBACK")
        started = time.monotonic()
        try:
            turn, claim = await asyncio.gather(
                runtime.run_turn(thread.thread_id, "任务", request_id="r"),
                requests.claim(uuid4(), "command-1", "thread/read", {"threadId": "t"}),
            )
        finally:
            holder.close()
        waited = time.monotonic() - started
    assert turn.status == TurnStatus.COMPLETED and turn.error is None
    assert claim.created and claim.record.state == "accepted"
    assert waited >= 0.7


async def test_the_lock_wait_is_bounded_and_ends_as_retryable_storage_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SQLiteSessionStore(tmp_path / "s.db")
    async with AgentRuntime(store, FakeProvider()) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        monkeypatch.setattr(session_sqlite, "SESSION_LOCK_WAIT_MILLISECONDS", 200)
        holder = _write_lock(store.path)
        try:
            with pytest.raises(KernelError) as error:
                await runtime.run_turn(thread.thread_id, "任务", request_id="r")
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        monkeypatch.undo()
    assert error.value.code == "storage_busy" and error.value.retryable
