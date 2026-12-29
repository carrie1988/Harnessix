"""真实的产品服务进程，只有模型是写好的。由界面测试启动，不参与发行。"""

import asyncio
import sys
from pathlib import Path

from agentweft.testing.models import ScriptedModel

from harnessix.app_server.server import AgentProtocolServer
from harnessix.app_server.stdio import run_stdio
from harnessix.host.postgres import embedded_postgres
from tests.host.sessions import running_service


async def _serve(state: Path, workspace: Path) -> None:
    """处理协议请求直到输入结束。"""
    model = ScriptedModel(always="stdio恢复完成")
    async with embedded_postgres(state) as dsn, running_service(dsn, workspace, model) as service:
        await run_stdio(AgentProtocolServer(service), sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    asyncio.run(_serve(Path(sys.argv[1]), Path(sys.argv[2])))
