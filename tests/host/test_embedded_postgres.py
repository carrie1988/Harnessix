"""内嵌数据库随宿主启动与停止，数据可以备份、恢复和删除。"""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import psutil
import psycopg
import pytest

from harnessix.domain.errors import KernelError
from harnessix.host.postgres import embedded_postgres, workspace_postgres
from harnessix.product_state.backup import Deadline, backup_state
from harnessix.product_state.owner import product_state_owner
from harnessix.product_state.restore import restore_state

# 停止数据库最多等待多久。
_PATIENCE_S = 15.0
_AS_ROOT = os.name != "nt" and os.getuid() == 0


@pytest.fixture
def state(tmp_path: Path) -> Path:
    """一个新的状态目录。"""
    with product_state_owner(tmp_path / "state") as root:
        return root


async def _note(state: Path, text: str) -> None:
    """启动数据库并写入一行。"""
    async with embedded_postgres(state) as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS note (text text)")
            conn.execute("INSERT INTO note VALUES (%s)", (text,))


async def _notes(state: Path) -> list[str]:
    """启动数据库并读出全部内容。"""
    async with embedded_postgres(state) as dsn:
        with psycopg.connect(dsn) as conn:
            return [row[0] for row in conn.execute("SELECT text FROM note").fetchall()]


async def test_data_survives_a_backup_and_a_restore(state: Path, tmp_path: Path) -> None:
    await _note(state, "一")
    assert not workspace_postgres(state).running()
    manifest = backup_state(state, tmp_path / "backup", Deadline(30))
    await _note(state, "二")
    assert await _notes(state) == ["一", "二"]
    restore_state(
        state,
        tmp_path / "backup",
        restore_id=uuid4(),
        confirmed=manifest.backup_id,
        deadline=Deadline(30),
    )
    assert await _notes(state) == ["一"]


@pytest.mark.skipif(os.name == "nt", reason="Windows 的数据都在状态目录中")
async def test_discarding_removes_what_is_kept_outside_the_state(state: Path) -> None:
    await _note(state, "一")
    server = workspace_postgres(state)
    assert server.root.exists()
    server.discard()
    assert not server.root.exists()


@pytest.mark.skipif(not _AS_ROOT, reason="需要以 root 运行")
async def test_root_gives_the_database_to_an_unprivileged_user(state: Path) -> None:
    import pwd

    owner = pwd.getpwnam("nobody").pw_uid
    async with embedded_postgres(state):
        server = workspace_postgres(state)
        pid = int((server.data / "postmaster.pid").read_text(encoding="utf-8").splitlines()[0])
        assert set(psutil.Process(pid).uids()) == {owner}
        for path in (server.root, server.data):
            found = path.stat()
            assert (found.st_uid, found.st_mode & 0o077) == (owner, 0)
    server.discard()


def test_the_database_stops_when_its_host_is_killed(state: Path) -> None:
    program = (
        "import asyncio, pathlib, sys\n"
        "from harnessix.host.postgres import embedded_postgres, run_host\n"
        "async def main():\n"
        "    async with embedded_postgres(pathlib.Path(sys.argv[1])):\n"
        "        print('ready', flush=True)\n"
        "        await asyncio.sleep(60)\n"
        "run_host(main())\n"
    )
    command = [sys.executable, "-c", program, str(state)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as host:
        assert host.stdout is not None
        assert host.stdout.readline() == "ready\n"
        server = workspace_postgres(state)
        assert server.running()
        host.kill()
    limit = time.monotonic() + _PATIENCE_S
    while server.running() and time.monotonic() < limit:
        time.sleep(0.05)
    assert not server.running()


async def test_a_cancelled_start_leaves_no_database_running(state: Path) -> None:
    starting = asyncio.create_task(_note(state, "一"))
    await asyncio.sleep(0.05)
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    assert not workspace_postgres(state).running()


_USER = pytest.param("user", marks=pytest.mark.skipif(os.name == "nt", reason="没有用户编号"))


@pytest.mark.parametrize("problem", [_USER, "data"])
async def test_a_failed_start_says_why(state: Path, monkeypatch, problem: str) -> None:
    if problem == "user":
        monkeypatch.setattr("os.getuid", lambda: 987_654)
        expected = "编号 987654"
    else:
        # 磁盘写满或初始化中断后，数据目录不完整。
        (state / "postgres" / "data").mkdir(parents=True)
        expected = "not a database cluster directory"
    with pytest.raises(KernelError, match=expected) as error:
        async with embedded_postgres(state):
            pass
    assert error.value.code == "database_unavailable"
