"""真实SQLite维护拒绝、候选预检与受管工作线程；不构造模型请求。"""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import asynccontextmanager, closing
from uuid import uuid4

import pytest

from harnessix.agent.runtime import AgentRuntime
from harnessix.domain.errors import KernelError
from harnessix.models.scripted import FakeProvider
from harnessix.session.capacity import capacity_report
from harnessix.session.maintenance_io import MaintenanceIOControl, run_maintenance_io
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.session.store_publication import SessionPublicationBinding
from tests.agent.test_publication import protected


@asynccontextmanager
async def _keyed(tmp_path):
    with protected() as scope:
        binding = SessionPublicationBinding(uuid4(), uuid4(), bytes(range(32)), scope)
        try:
            store = SQLiteSessionStore(tmp_path / "authenticated.db", publication=binding)
            async with AgentRuntime(
                store, FakeProvider(), public_output_protection=scope
            ) as runtime:
                thread = await runtime.create_thread(tmp_path.as_posix())
                thread = await runtime.archive_thread(thread.thread_id, reason="维护边界")
            yield store, thread
        finally:
            binding.close()


async def _legacy(path):
    store = SQLiteSessionStore(path)
    async with AgentRuntime(store, FakeProvider()) as runtime:
        thread = await runtime.create_thread(path.parent.as_posix())
    return store, thread


def _backup(store, destination):
    with (
        closing(sqlite3.connect(store.path)) as source,
        closing(sqlite3.connect(destination)) as target,
    ):
        source.backup(target)


def _sql(path, query, values=()):
    with closing(sqlite3.connect(path)) as database:
        database.execute(query, values)
        database.commit()


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _no_staging(path):
    assert not list(path.parent.glob(f".{path.name}.restore-*.tmp*"))


async def test_capacity_without_binding_cannot_downgrade_authenticated_store(tmp_path):
    async with _keyed(tmp_path) as (store, _):
        async with store._connection() as database:
            await database.execute("BEGIN")
            with pytest.raises(KernelError) as refused:
                await capacity_report(database, store.path)
            assert refused.value.code == "publication_key_unavailable"


async def test_owned_worker_deadline_and_cancel_are_not_retried(tmp_path):
    calls = 0

    def operation(control):
        nonlocal calls
        calls += 1
        control.checkpoint()
        (tmp_path / "unexpected").write_text("written")

    with pytest.raises(KernelError) as refused:
        await run_maintenance_io(operation, budget_seconds=0)
    assert refused.value.code == "maintenance_io_timeout"
    assert calls == 1
    assert not (tmp_path / "unexpected").exists()
    control = MaintenanceIOControl()
    control.cancel()
    assert control.interrupt() == 1
