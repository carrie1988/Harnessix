"""产品服务进程把MCP启动结果交给握手结果：没连上的Server（ADR 0127第2版）与跳过的工具（第3版）。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

from harnessix.mcp.runtime import McpSkippedTool
from harnessix.product_actions.action_runtime import ProductActionRuntimeOwner
from harnessix.product_actions.extension_composition import ProductExtensions
from harnessix.product_actions.mcp_composition import ProductMcp
from harnessix.product_runtime.server import _mcp_startup_notices
from harnessix.protocol.contracts import SkippedMcpTool, UnavailableMcpServer


def _owner(extensions: ProductExtensions) -> ProductActionRuntimeOwner:
    return cast(ProductActionRuntimeOwner, SimpleNamespace(extensions=extensions))


def test_failed_servers_are_listed_in_start_order() -> None:
    mcp = ProductMcp((), (("git", "mcp_startup_timeout"), ("memory", "mcp_connection_failed")))

    assert _mcp_startup_notices(_owner(ProductExtensions(mcp=mcp)))["unavailable_mcp_servers"] == (
        UnavailableMcpServer(server_id="git", reason="mcp_startup_timeout"),
        UnavailableMcpServer(server_id="memory", reason="mcp_connection_failed"),
    )


def test_skipped_tools_are_listed_with_their_server_and_reason() -> None:
    skipped = (
        McpSkippedTool(server_id="github", name="create_issue", reason="mcp_tool_schema_invalid"),
        McpSkippedTool(server_id="github", name="huge", reason="mcp_tool_definition_invalid"),
    )
    mcp = ProductMcp((), (), skipped)

    assert _mcp_startup_notices(_owner(ProductExtensions(mcp=mcp))) == {
        "unavailable_mcp_servers": (),
        "skipped_mcp_tools": (
            SkippedMcpTool(
                server_id="github", tool="create_issue", reason="mcp_tool_schema_invalid"
            ),
            SkippedMcpTool(server_id="github", tool="huge", reason="mcp_tool_definition_invalid"),
        ),
    }


def test_no_servers_or_all_connected_means_nothing_to_report() -> None:
    nothing = {"unavailable_mcp_servers": (), "skipped_mcp_tools": ()}
    assert _mcp_startup_notices(_owner(ProductExtensions())) == nothing
    assert _mcp_startup_notices(_owner(ProductExtensions(mcp=ProductMcp((), ())))) == nothing


def test_the_lists_are_bounded_by_the_protocol_limits() -> None:
    failures = tuple((f"s{index}", "mcp_connection_failed") for index in range(70))
    skipped = tuple(
        McpSkippedTool(server_id="big", name=f"t{index}", reason="mcp_tool_schema_invalid")
        for index in range(300)
    )

    reported = _mcp_startup_notices(
        _owner(ProductExtensions(mcp=ProductMcp((), failures, skipped)))
    )

    assert len(reported["unavailable_mcp_servers"]) == 64
    assert reported["unavailable_mcp_servers"][0].server_id == "s0"
    assert len(reported["skipped_mcp_tools"]) == 256
    assert reported["skipped_mcp_tools"][0].tool == "t0"
