"""MCP启动结果在终端界面上的说明：状态栏一段文字与F1帮助条目。

两类情况：服务端启动时没连上的Server（握手结果的`unavailable_mcp_servers`，ADR 0127第2版），
以及连上的Server因定义不合规而跳过的工具（`skipped_mcp_tools`，ADR 0127第3版）。原因按
`mcp_problem_text`的固定说明显示，不显示Server的输出。
"""

from __future__ import annotations

from harnessix.product_config.mcp_status import mcp_problem_text
from harnessix.product_ui.error_help import ProductErrorHelp
from harnessix.protocol.contracts import SkippedMcpTool, UnavailableMcpServer

# F1帮助条目对应的用户文档章节。
_DOC_ANCHOR = "docs/operations/mcp.md#常见问题"
# F1帮助里最多逐个列出几个跳过的工具；更多时只说还有几个，窗口放得下。
_MAX_LISTED_TOOLS = 20


def mcp_status_segment(
    servers: tuple[UnavailableMcpServer, ...], skipped: tuple[SkippedMcpTool, ...] = ()
) -> str:
    """状态栏里关于MCP启动结果的一段，接在其他状态之后。

    Args:
        servers: 没连上的MCP Server。
        skipped: 连上的Server跳过的工具。

    Returns:
        都没有时为空字符串。没连上的Server：一个时写出名字，例如“ · MCP github 没有启动（F1）”，
        多个时写个数。跳过的工具：都属于一个Server时写出名字，例如“ · MCP github 跳过 3 个工具
        （F1）”，否则只写个数。两类都有时依次接上。
    """
    segment = ""
    if len(servers) == 1:
        segment = f" · MCP {servers[0].server_id} 没有启动（F1）"
    elif servers:
        segment = f" · {len(servers)} 个 MCP Server 没有启动（F1）"
    owners = {item.server_id for item in skipped}
    if len(owners) == 1:
        segment += f" · MCP {skipped[0].server_id} 跳过 {len(skipped)} 个工具（F1）"
    elif owners:
        segment += f" · MCP 跳过 {len(skipped)} 个工具（F1）"
    return segment


def mcp_startup_help(
    servers: tuple[UnavailableMcpServer, ...], skipped: tuple[SkippedMcpTool, ...] = ()
) -> ProductErrorHelp | None:
    """F1帮助里说明哪些MCP Server没有启动、哪些工具被跳过、为什么、接下来怎么办。

    Args:
        servers: 没连上的MCP Server。
        skipped: 连上的Server跳过的工具。

    Returns:
        都没有时为None；只有一类时为该类的帮助；两类都有时合成一条，先说没启动的Server。
    """
    parts = [
        item for item in (_unavailable_help(servers), _skipped_help(skipped)) if item is not None
    ]
    if len(parts) < 2:
        return parts[0] if parts else None
    first, second = parts
    return ProductErrorHelp(
        first.code,
        "有 MCP Server 没有启动，也有工具被跳过",
        f"{first.cause}{second.cause}",
        f"{first.impact}{second.impact}",
        f"{first.action}\n{second.action}",
        _DOC_ANCHOR,
    )


def _unavailable_help(servers: tuple[UnavailableMcpServer, ...]) -> ProductErrorHelp | None:
    """没连上的Server的帮助：每个Server一行原因。

    Args:
        servers: 没连上的MCP Server。

    Returns:
        没有时为None；否则为一条帮助。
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


def _skipped_help(skipped: tuple[SkippedMcpTool, ...]) -> ProductErrorHelp | None:
    """跳过的工具的帮助：每个工具一行原因，最多列出`_MAX_LISTED_TOOLS`个。

    Args:
        skipped: 连上的Server跳过的工具。

    Returns:
        没有时为None；否则为一条帮助。
    """
    if not skipped:
        return None
    listed = skipped[:_MAX_LISTED_TOOLS]
    reasons = "".join(
        f"\n- {item.server_id} 的 {item.tool}：{mcp_problem_text(item.reason)}" for item in listed
    )
    if len(skipped) > len(listed):
        reasons += f"\n- 另有 {len(skipped) - len(listed)} 个工具"
    return ProductErrorHelp(
        "mcp_tools_skipped",
        "有 MCP 工具被跳过",
        reasons,
        "这些工具本次会话用不了，Agent 也看不到它们；同一 Server 的其他工具照常可用。",
        "这是 Server 自己的工具定义有问题，Harnessix 这边改不了。可以把 Server 升级到新版本，"
        "或把上面的原因告诉 Server 的作者；用不到这些工具时可以不管。",
        _DOC_ANCHOR,
    )
