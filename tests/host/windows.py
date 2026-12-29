"""Windows 上的测试数据库：用产品自己的实现代替框架的实现。"""

from collections.abc import Iterator

import pytest
from agentweft.testing.postgres import PRISTINE

from harnessix.host.windows_postgres import WindowsPostgres


@pytest.fixture(scope="session")
def postgres(tmp_path_factory: pytest.TempPathFactory) -> Iterator[WindowsPostgres]:
    """启动临时数据库，测试会话结束后停止。"""
    server = WindowsPostgres(tmp_path_factory.mktemp("database"))
    server.prepare()
    try:
        server.start("fsync=off", "max_connections=200")
        server.migrate()
        server.clone(PRISTINE)
        yield server
    finally:
        server.discard()
