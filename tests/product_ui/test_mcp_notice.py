"""MCP启动结果在状态栏提示、F1说明原因与办法。

见ADR 0127第2版。
"""

from __future__ import annotations

from harnessix.product_ui.controller import ControllerPhase
from harnessix.product_ui.interaction_screens import HelpScreen
from harnessix.product_ui.mcp_notice import mcp_startup_help, mcp_status_segment
from harnessix.protocol.contracts import UnavailableMcpServer
from harnessix.sdk import InProcessAgentTransport
from tests.helpers import wait_until

_GITHUB = UnavailableMcpServer(server_id="github", reason="mcp_startup_timeout")
_MEMORY = UnavailableMcpServer(server_id="memory", reason="mcp_connection_failed")


def test_status_bar_names_one_server_and_counts_several() -> None:
    assert mcp_status_segment(()) == ""
    assert mcp_status_segment((_GITHUB,)) == " · MCP github 没有启动（F1）"
    assert mcp_status_segment((_GITHUB, _MEMORY)) == " · 2 个 MCP Server 没有启动（F1）"


def test_help_says_which_server_why_and_what_to_do() -> None:
    assert mcp_startup_help(()) is None
    help_item = mcp_startup_help((_GITHUB, _MEMORY))

    assert help_item is not None and help_item.title == "有 MCP Server 没有启动"
    assert "- github：120 秒内没有完成启动" in help_item.cause
    assert "- memory：启动或握手失败" in help_item.cause
    assert "mcp_startup_timeout" not in help_item.cause
    assert "在终端里单独运行它的命令" in help_item.action
    assert "harnessix mcp untrust" in help_item.action


def test_unknown_reason_is_shown_as_is_rather_than_hidden() -> None:
    odd = UnavailableMcpServer(server_id="x", reason="mcp_something_new")
    help_item = mcp_startup_help((odd,))

    assert help_item is not None and "- x：mcp_something_new" in help_item.cause


async def test_handshake_failures_reach_the_status_bar_and_f1(product) -> None:
    connect = lambda: InProcessAgentTransport(product.server(unavailable_mcp_servers=(_GITHUB,)))  # noqa: E731
    with product.controller(connect) as controller:
        app = product.app(controller)
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(lambda: controller.state.phase is ControllerPhase.READY)
            assert controller.state.unavailable_mcp_servers == (_GITHUB,)
            status = app.query_one("#status")
            await wait_until(lambda: "MCP github 没有启动（F1）" in str(status.render()))

            await pilot.press("f1")
            await wait_until(lambda: isinstance(app.screen, HelpScreen))
            help_item = app.screen.help_item
            assert help_item is not None and help_item.code == "mcp_server_unavailable"
            assert "github：120 秒内没有完成启动" in help_item.cause
