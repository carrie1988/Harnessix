"""dcode 自带工具之外的工具：沙箱外的命令、网页读取与搜索，以及 MCP 工具。"""

import json
import os
import tempfile
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from deepagents.backends.local_shell import LocalShellBackend
from deepagents_code.mcp_tools import MCPServerInfo, get_mcp_tools
from deepagents_code.tools import create_web_search_tool, fetch_url
from langchain_core.tools import BaseTool, StructuredTool, tool
from pydantic import Field

from harnessix.coding import MCP_STARTUP_SECONDS
from harnessix.product_config.mcp_config import ResolvedMcpServer
from harnessix.protocol.tool_names import RUN_ON_HOST


def host_command_tool(host: LocalShellBackend) -> BaseTool:
    """创建在沙箱外执行命令的工具。每次执行都由用户审批，见 `Rules`。

    Args:
        host: 沙箱外的执行环境。

    Returns:
        工具，结果附带退出码。
    """

    async def run_on_host(
        command: Annotated[str, Field(description="命令，由 bash 解释")],
        reason: Annotated[str, Field(description="为什么必须在沙箱外执行，展示给用户")],
    ) -> tuple[str, dict[str, int | None]]:
        """在沙箱外执行一条命令，可以联网。用于安装依赖或提交 Git 等沙箱内无法完成的操作。

        Args:
            command: 命令。
            reason: 理由。

        Returns:
            输出与退出码。
        """
        done = await host.aexecute(command)
        return f"{done.output}\n[退出码 {done.exit_code}]", {"exit_code": done.exit_code}

    return StructuredTool.from_function(
        coroutine=run_on_host, name=RUN_ON_HOST, response_format="content_and_artifact"
    )


def web_tools() -> list[BaseTool]:
    """创建 dcode 的联网工具。它们在本进程中执行，不能访问内网地址，每次都由用户审批。

    Returns:
        读取网页的工具；设置了环境变量 `TAVILY_API_KEY` 时还有搜索工具。
    """
    key = os.environ.get("TAVILY_API_KEY")
    return [tool(fetch_url), *([create_web_search_tool(key)] if key else [])]


@dataclass(frozen=True, slots=True)
class McpTools:
    """已经连接的 MCP 工具。

    Attributes:
        tools: 工具，名称带有服务名前缀。
        servers: 各个服务的状态，dcode 据此告诉模型哪些服务不可用。
    """

    tools: list[BaseTool] = field(default_factory=list)
    servers: list[MCPServerInfo] = field(default_factory=list)

    @property
    def failures(self) -> dict[str, str]:
        """没有连上的服务与原因码。dcode 的说明会建议修改本应用没有的配置，因此不直接使用。"""
        limit_ms = MCP_STARTUP_SECONDS * 1000
        return {
            server.name: "mcp_startup_timeout"
            if (server.duration_ms or 0) >= limit_ms
            else "mcp_connection_failed"
            for server in self.servers
            if server.error
        }


@asynccontextmanager
async def mcp_tools(
    servers: Sequence[ResolvedMcpServer], cwd: Path, private: Path
) -> AsyncIterator[McpTools]:
    """用 dcode 连接用户信任的 MCP 服务，使用期间保持连接。一个服务连接失败不影响其他服务。

    Args:
        servers: 用户信任的服务。
        cwd: 工作目录。
        private: 只有当前用户能访问的目录，连接期间存放连接参数。

    Yields:
        工具与服务状态。
    """
    if not servers:
        yield McpTools()
        return
    connections = {
        server.definition.server_id: {
            "command": str(server.command),
            "args": [*server.arguments],
            "env": {**server.environment},
            "cwd": str(cwd),
        }
        for server in servers
    }
    # dcode 只接受文件。参数中可能有密钥，因此读取后立即删除；Windows 上写完关闭之后才能再次打开。
    with tempfile.NamedTemporaryFile(
        "w", suffix=".json", dir=private, encoding="utf-8", delete_on_close=False
    ) as file:
        json.dump({"mcpServers": connections}, file)
        file.close()
        tools, manager, found = await get_mcp_tools(file.name)
    try:
        yield McpTools(tools, found)
    finally:
        if manager:
            await manager.cleanup()
