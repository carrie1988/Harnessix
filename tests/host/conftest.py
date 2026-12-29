"""用真实的数据库、引擎与 dcode 执行对话，只有模型是写好的。"""

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from agentweft.testing.fixtures import dsn
from agentweft.testing.models import ScriptedModel

from tests.host.sessions import Session, open_session

if os.name == "nt":
    # 框架的测试数据库使用套接字，不能在 Windows 上运行。
    from tests.host.windows import postgres
else:
    from agentweft.testing.fixtures import postgres

__all__ = ["dsn", "postgres"]

# 一次启动最多持续多久，超过说明有任务卡住了。
_PATIENCE_S = 20.0


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """一个空的工作区。"""
    path = tmp_path / "workspace"
    path.mkdir()
    return path.resolve()


@pytest.fixture
def model() -> ScriptedModel:
    """写好回复的模型，由各测试填写 `steps`。"""
    return ScriptedModel()


@pytest.fixture
def opened(
    dsn: Callable[[str], str], workspace: Path, model: ScriptedModel
) -> Callable[..., Session]:
    """启动产品服务的函数，同一个测试中可以多次启动，模拟进程重启。"""

    owner = dsn("owner")

    @asynccontextmanager
    async def start(**options: object) -> AsyncIterator[Session]:
        options.setdefault("model", model)
        async with asyncio.timeout(_PATIENCE_S), open_session(owner, workspace, **options) as it:
            yield it

    return start


@pytest.fixture
async def session(opened: Callable[..., Session]) -> AsyncIterator[Session]:
    """已经启动的产品服务与一个新会话。"""
    async with opened() as running:
        yield running
