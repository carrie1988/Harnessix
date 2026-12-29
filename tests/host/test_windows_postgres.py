"""Windows 的数据库实现：监听本机端口，没有密码不能连接。

除了访问权限与隐藏窗口，它在其他系统上的行为相同，因此也在那里测试。
"""

import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest

from harnessix.host import windows_postgres
from harnessix.host.windows_postgres import WindowsPostgres


@pytest.fixture(autouse=True)
def _permissions(monkeypatch: pytest.MonkeyPatch) -> None:
    """其他系统没有 Windows 的访问权限。"""
    if os.name != "nt":
        monkeypatch.setattr(windows_postgres, "_keep_private", lambda _: None)


@pytest.fixture
def server(tmp_path: Path) -> Iterator[WindowsPostgres]:
    """已经启动并建好表的数据库。"""
    made = WindowsPostgres(tmp_path)
    made.prepare()
    try:
        made.start("fsync=off")
        made.migrate()
        yield made
    finally:
        made.discard()


def test_only_the_password_opens_the_database(server: WindowsPostgres) -> None:
    dsn = server.dsn()
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM agentweft.runs").fetchone() == (0,)
    guessed = " ".join(part for part in dsn.split() if not part.startswith("password="))
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(f"{guessed} password=wrong")
    # 框架创建的其他账号没有密码，不能登录。
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(server.dsn(user="dev_api"))


def test_data_and_password_survive_a_restart(server: WindowsPostgres, tmp_path: Path) -> None:
    with psycopg.connect(server.dsn(), autocommit=True) as conn:
        conn.execute("CREATE TABLE note (text text)")
    server.stop()
    assert not server.running()

    again = WindowsPostgres(tmp_path)
    again.prepare()
    again.start()
    with psycopg.connect(again.dsn()) as conn:
        assert conn.execute("SELECT count(*) FROM note").fetchone() == (0,)


def test_the_guard_stops_the_database(server: WindowsPostgres) -> None:
    guard = server.guard()
    assert server.running()
    guard.communicate()
    assert not server.running()


@pytest.mark.skipif(os.name != "nt", reason="只有 Windows 有访问控制列表")
def test_only_the_current_user_can_read_the_data(server: WindowsPostgres) -> None:
    for path in (server.root, server.data, server.root / "password"):
        listing = subprocess.run(["icacls", path], capture_output=True, text=True, check=True)
        accounts = [line for line in listing.stdout.splitlines() if ":(" in line]
        assert len(accounts) == 2, listing.stdout


@pytest.mark.skipif(os.name == "nt", reason="另一种实现见 test_embedded_postgres.py")
def test_it_is_not_used_elsewhere(tmp_path: Path) -> None:
    from harnessix.host.posix_postgres import PosixPostgres
    from harnessix.host.postgres import workspace_postgres

    assert isinstance(workspace_postgres(tmp_path), PosixPostgres)
