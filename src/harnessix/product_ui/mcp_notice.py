"""服务端启动时没连上的MCP Server在终端界面上的说明：状态栏一段文字与F1帮助条目（ADR 0127第2版）。

数据来自握手结果的`unavailable_mcp_servers`；原因按`mcp_problem_text`的固定说明显示，不显示
Server的输出。
"""

from __future__ import annotations

from harnessix.product_config.mcp_status import mcp_problem_text
from harnessix.product_ui.error_help import ProductErrorHelp
from harnessix.protocol.contracts import UnavailableMcpServer

# F1帮助条目对应的用户文档章节。
_DOC_ANCHOR = "docs/operations/mcp.md#常见问题"


def mcp_status_segment(servers: tuple[UnavailableMcpServer, ...]) -> str:
    """状态栏里关于没连上的MCP Server的一段，接在其他状态之后。

    Args:
        servers: 没连上的MCP Server。

    Returns:
        没有时为空字符串；一个时写出名字，例如“ · MCP github 没有启动（F1）”；多个时写个数。
    """
    if not servers:
        return ""
    if len(servers) == 1:
        return f" · MCP {servers[0].server_id} 没有启动（F1）"
    return f" · {len(servers)} 个 MCP Server 没有启动（F1）"


def mcp_startup_help(servers: tuple[UnavailableMcpServer, ...]) -> ProductErrorHelp | None:
    """F1帮助里说明哪些MCP Server没有启动、为什么、接下来怎么办。

    Args:
        servers: 没连上的MCP Server。

    Returns:
        没有时为None；否则为一条帮助，原因里每个Server一行。
    """
    if not servers:
        return None
    reasons = "".join(
        f"\n- {server.server_id}：{mcp_problem_text(server.reason)}" for server in servers
    )
    return ProductErrorHelp(
        "mcp_server_unavailable",
        "有 MCP Server 没有启动",
        reasons,
        "这些 Server 的工具本次会话用不了；其他 Server 和其余功能照常。",
        "在终端里单独运行它的命令，看能不能启动、报了什么错。第一次运行 npx、uvx 要先下载包，"
        "可以这样先运行一次让它下载好；网络需要代理时，确认启动 Harnessix 的终端里设置了 "
        "HTTPS_PROXY。也可以运行 harnessix code doctor 检查配置。修好后重新打开 Harnessix；"
        "不再需要它时运行 harnessix mcp untrust <名称>。",
        _DOC_ANCHOR,
    )
