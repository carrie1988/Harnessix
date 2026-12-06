"""产品服务进程把启动时没连上的MCP Server交给握手结果（ADR 0127第2版）。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

from harnessix.product_actions.action_runtime import ProductActionRuntimeOwner
from harnessix.product_actions.extension_composition import ProductExtensions
from harnessix.product_actions.mcp_composition import ProductMcp
from harnessix.product_runtime.server import _unavailable_mcp_servers
from harnessix.protocol.contracts import UnavailableMcpServer


def _owner(extensions: ProductExtensions) -> ProductActionRuntimeOwner:
    return cast(ProductActionRuntimeOwner, SimpleNamespace(extensions=extensions))


def test_failed_servers_are_listed_in_start_order() -> None:
    mcp = ProductMcp((), (("git", "mcp_startup_timeout"), ("memory", "mcp_connection_failed")))

    assert _unavailable_mcp_servers(_owner(ProductExtensions(mcp=mcp))) == (
        UnavailableMcpServer(server_id="git", reason="mcp_startup_timeout"),
        UnavailableMcpServer(server_id="memory", reason="mcp_connection_failed"),
    )


def test_no_servers_or_all_connected_means_nothing_to_report() -> None:
    assert _unavailable_mcp_servers(_owner(ProductExtensions())) == ()
    assert _unavailable_mcp_servers(_owner(ProductExtensions(mcp=ProductMcp((), ())))) == ()


def test_the_list_is_bounded_by_the_protocol_limit() -> None:
    failures = tuple((f"s{index}", "mcp_connection_failed") for index in range(70))

    reported = _unavailable_mcp_servers(_owner(ProductExtensions(mcp=ProductMcp((), failures))))

    assert len(reported) == 64 and reported[0].server_id == "s0"
