"""界面测试的公共部分：引擎、协议与界面都是真实的，只有模型是写好的。"""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import pytest
from agentweft.contracts import ModelClient

from harnessix.app_server.server import AgentProtocolServer
from harnessix.app_server.service import AgentApplicationService
from harnessix.product_ui.app import ProductApp
from harnessix.product_ui.controller import ProductController, StartRequest
from harnessix.product_ui.session import RecoverableAgentSession
from harnessix.product_ui.state_store import ClientStateStore
from harnessix.sdk import AgentClient, InProcessAgentTransport
from tests.host.conftest import dsn, model, postgres, workspace
from tests.host.sessions import running_service

__all__ = ["dsn", "model", "postgres", "workspace"]

# 一个用例最多持续多久，超过说明有任务卡住了。
_PATIENCE_S = 40.0


@dataclass(frozen=True)
class Product:
    """正在运行的产品服务，界面可以多次连接。

    Attributes:
        service: 应用服务。
        workspace: 工作区。
        client_state: 界面状态目录。
    """

    service: AgentApplicationService
    workspace: Path
    client_state: Path

    def server(self, **options: object) -> AgentProtocolServer:
        """新建协议服务端。关闭连接时服务随之停止等待事件，因此每个连接使用自己的服务。"""
        service = AgentApplicationService(self.service.engine, self.workspace)
        return AgentProtocolServer(service, **options)

    def transport(self) -> InProcessAgentTransport:
        """新建一个连接。"""
        return InProcessAgentTransport(self.server())

    @asynccontextmanager
    async def connected(self, **options: object) -> AsyncIterator[AgentClient]:
        """连接一个完成握手的 SDK 客户端。"""
        async with AgentClient(self.transport(), **options) as client:
            yield client

    @contextmanager
    def controller(
        self, connect: Callable[[], InProcessAgentTransport] | None = None, **options: object
    ) -> Iterator[ProductController]:
        """打开界面状态目录，创建尚未启动的控制器。"""
        with ClientStateStore(self.client_state, workspace_identity=str(self.workspace)) as store:
            session = RecoverableAgentSession(store, connect or self.transport)
            yield ProductController(session, **options)

    def request(self, thread_id: UUID | None = None) -> StartRequest:
        """在这个工作区启动界面的参数。"""
        return StartRequest(workspace=str(self.workspace), resume_thread_id=thread_id)

    def app(self, controller: ProductController, **options: object) -> ProductApp:
        """创建界面。"""
        return ProductApp(controller, self.request(), **options)


@pytest.fixture
def launch(
    dsn: Callable[[str], str], workspace: Path, model: ModelClient, tmp_path: Path
) -> Callable[..., AbstractAsyncContextManager[Product]]:
    """启动产品服务的函数，可以换模型或能力。"""

    @asynccontextmanager
    async def start(**options: object) -> AsyncIterator[Product]:
        options = {"model": model, "trusted": True, "confine": unconfined, **options}
        async with (
            asyncio.timeout(_PATIENCE_S),
            running_service(dsn("owner"), workspace, **options) as service,
        ):
            yield Product(service, workspace, tmp_path / "client")

    return start


@pytest.fixture
async def product(launch: Callable[..., AbstractAsyncContextManager[Product]]) -> AsyncIterator:
    """使用 `model` 的产品服务。修改文件与沙箱外的命令需要审批。"""
    async with launch() as running:
        yield running


def unconfined(boundary: object, cwd: Path, command: list[str]) -> list[str]:
    """不加限制的“沙箱”。"""
    return command
