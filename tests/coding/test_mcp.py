"""MCP 服务没有连上时告诉用户的原因。"""

from deepagents_code.mcp_tools import MCPServerInfo

from harnessix.coding import MCP_STARTUP_SECONDS
from harnessix.coding.tools import McpTools


def test_a_slow_server_is_told_apart_from_a_broken_one() -> None:
    limit = MCP_STARTUP_SECONDS * 1000
    servers = [
        MCPServerInfo(name="ready", transport="stdio", duration_ms=limit - 1),
        MCPServerInfo("slow", "stdio", status="error", error="timed out", duration_ms=limit),
        MCPServerInfo("broken", "stdio", status="error", error="closed", duration_ms=20),
    ]

    assert McpTools(servers=servers).failures == {
        "slow": "mcp_startup_timeout",
        "broken": "mcp_connection_failed",
    }
