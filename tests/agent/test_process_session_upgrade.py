from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import subprocess
import sys
from importlib.resources import files
from pathlib import Path
from uuid import UUID

import pytest

from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.reducer import replay

_SESSION_MIGRATION_SHA256 = (
    "f511dc6c2c86db4995b8a68b7812d8e6072aa82a1f19b0a559e0975a9e7d2c95",
    "043a8da8a557c8eaf18562d0e1679eb7fb56d1203b54cf866fb4d6684e6a0a33",
    "3c9b395782a2fc000382dd6cdfb2f215c9b04b96b7d0b2a0ab06657af9813b04",
    "301f45039593a6a75237ee1c5e7a0185a71d3603cac589b7b815af1410bfc04d",
    "1ef506e410816cb889d50957c7860a0907635d473d790ebcc632a959d4fd8a85",
    "b9189c639e65e67c93b0bfc5e8158ef4acf9b3392da2435d781aa36f97b431a0",
    "251f0b9b7c87413cab9488cd751541eead40d3a5d76279e9095ebd61fd57b847",
    "a6b6733ad430adf1bc2a41b69492d6376b551278ff75b2ac6c1dc95c2443c6ca",
    "67f19391a613b5525a5404732cc2a2429337fb8a8c5ae10f035c4ee98c5227a7",
    "fbcda6a8f05001fb1834aae2c75ed8e96d052632c8627777b62dabd5edb5b3fa",
    "12295e83c718c367ae0da730ea39395663728752d33cc24b620d3ee5c70104e2",
    "bb8961f08bc15171001340df72140984aec2889b279243c08be34ef4ae04f918",
    "e1e5af67ccd809c8587b24ae962c22bf9eb18b2eb81ae13617fc1f74395c8b09",
    "42d2530f4bc718c3cfea3ede22c220d04e7aafb0990e2404039cde87ed8a6157",
    "304f1bf9e5c0170a9a3703c11d655ef8aae98438884ab80d2e4f098b6db22835",
    "5a1babc80cc700c9f372d61ecdcb4457ed6b9552267bcc24fe61b1cddd1f9fbb",
    "d6bdd00f06924d02580129a96e785e000e75e748d0195b64345cefb317b19b02",
    "4cbe8c146e4ed71f021e9be45b63da3b5b691115307412dd61e4ffcb277a2f9c",
    "926e3bbb1ee98971815166b9737032b8bc63ace9d6fb84bc887380606d654c7a",
    "a431bc67ae1ee6d41e615f338af94c17021042e335c147ef520757ec289c6a1b",
    "2f9b2447235b7aa22cf5860a1d1765f84a437de6037392f663fd56ee4687bf82",
    "63e4fa0983de87e2d6bc5c8e4a5bbc126c6de6351c0abec99aacacacc808a0b1",
    "e84af4b8debbe614e134822e3c2c59d3809c5e80e257dc1baae1c6a8a6fd8a42",
    "e27386cbfd7e1d4d9fd0f20eb01e893b4d11be0ed398e859a0a4017e97618a46",
    "29c9b787d35c9cf9c339b99195e3c751f652c18af12ac748d13f84b2b43fbdfa",
    "1ebdbb4cdc20d69c9ea4be5ce8073ae0d64776f36ae6f6ee5b197a743ffa4b35",
    "893108bb74049829535e5b31629a826c23966d0b34558a75b016e5ff8ee0eefb",
    "d5dc14568d8ba6dfdcc94a060a17fc5b9c6929d12cba33a562a8ccd5d25d0098",
    "4aab60066b1bde339ac5964f51b21a5bfa56469f57d2fff99dadf665b193fe2e",
    "49cfb3045930284211e88d1f3210ecf6a54d686d8bae43e822c8d7375d5075eb",
    "0c4203f385ceb42ceb191e0f847cd5fa3525e7ac5c33eb99870fd3defd72d380",
    "9712cb65d1a1e3c0fce3c601b3ca8e12cd50d6e38eca286bab49266624239846",
)


def legacy_v8_database(path: Path) -> tuple[UUID, list[str], str]:
    """真实 e0e8498 wheel 导出的 v8 transcript；手工建库仅用于退出点注入。"""
    fixture_path = Path(__file__).parent / "fixtures/session-v8.json"
    assert (
        hashlib.sha256(fixture_path.read_bytes()).hexdigest()
        == "f8c5413a0d0af920b6c1fcd4e7e286fb14b000045a5832b29663c26c11f02cc3"
    )
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    events = [json.dumps(event, ensure_ascii=False) for event in fixture["events"]]
    snapshot = json.dumps(fixture["snapshot"], ensure_ascii=False)
    thread_id = UUID(fixture["snapshot"]["thread_id"])
    root = files("harnessix.session.migrations")
    with sqlite3.connect(path) as database:
        database.execute("PRAGMA application_id = 1213748043")
        database.execute(
            "CREATE TABLE agent_migrations (version INTEGER PRIMARY KEY, checksum TEXT NOT NULL)"
        )
        for migration in sorted(root.iterdir(), key=lambda item: item.name):
            if not migration.name.endswith(".sql"):
                continue
            version = int(migration.name.split("_", 1)[0])
            if version > 9:
                continue
            sql = migration.read_text(encoding="utf-8")
            checksum = hashlib.sha256(sql.encode()).hexdigest()
            assert checksum == _SESSION_MIGRATION_SHA256[version - 1]
            database.executescript(sql)
            database.execute(
                "INSERT INTO agent_migrations VALUES (?, ?)",
                (version, checksum),
            )
        database.execute(
            "INSERT INTO agent_threads VALUES (?, ?, ?, ?, 8)",
            (
                str(thread_id),
                fixture["snapshot"]["sequence"],
                snapshot,
                hashlib.sha256(snapshot.encode()).hexdigest(),
            ),
        )
        database.executemany(
            "INSERT INTO agent_events VALUES (?, ?, ?, ?)",
            [
                (str(thread_id), event["sequence"], event["event_id"], encoded)
                for event, encoded in zip(fixture["events"], events, strict=True)
            ],
        )
    return thread_id, events, snapshot


@pytest.mark.parametrize("point", ["before_commit", "after_commit"])
async def test_real_migration10_exit_preserves_v8_bytes(tmp_path: Path, point: str) -> None:
    path = tmp_path / "session.db"
    thread_id, events, snapshot = legacy_v8_database(path)
    inode = path.stat().st_ino
    code = """
import asyncio, os, sys, aiosqlite
from harnessix.session.sqlite import SQLiteSessionStore
original = aiosqlite.Connection.execute
async def execute(self, sql, parameters=None):
    result = await original(self, sql, parameters)
    if (
        sql.startswith("INSERT INTO agent_migrations")
        and parameters[0] == 10
        and sys.argv[2] == "before_commit"
    ):
        os._exit(85)
    return result
aiosqlite.Connection.execute = execute
class Store(SQLiteSessionStore):
    async def _enable_wal(self):
        if sys.argv[2] == "after_commit":
            os._exit(85)
        await super()._enable_wal()
asyncio.run(Store(sys.argv[1]).initialize())
raise AssertionError("未到达 migration10 退出点")
"""
    child = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", code, str(path), point],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert child.returncode == 85, child.stderr
    assert path.stat().st_ino == inode
    with sqlite3.connect(path) as database:
        migration_count = 9 if point == "before_commit" else 32
        assert database.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert (
            database.execute(
                "SELECT version,checksum FROM agent_migrations ORDER BY version"
            ).fetchall()
            == list(enumerate(_SESSION_MIGRATION_SHA256, start=1))[:migration_count]
        )
        assert database.execute("SELECT projection_version FROM agent_threads").fetchone()[0] == 8
        assert database.execute("SELECT snapshot_json FROM agent_threads").fetchone()[0] == snapshot
        assert [
            row[0]
            for row in database.execute("SELECT event_json FROM agent_events ORDER BY sequence")
        ] == events

    store = SQLiteSessionStore(path)
    await store.initialize()
    assert replay(await store.events(thread_id)) == await store.get_thread(thread_id)
    with sqlite3.connect(path) as database:
        assert database.execute(
            "SELECT version,checksum FROM agent_migrations ORDER BY version"
        ).fetchall() == list(enumerate(_SESSION_MIGRATION_SHA256, start=1))
        assert database.execute("SELECT projection_version FROM agent_threads").fetchone()[0] == 8
        assert database.execute("SELECT snapshot_json FROM agent_threads").fetchone()[0] == snapshot
        assert [
            row[0]
            for row in database.execute("SELECT event_json FROM agent_events ORDER BY sequence")
        ] == events
