"""MCP启动结果在状态栏提示、F1说明原因与办法。

没连上的Server见ADR 0127第2版，跳过的工具见第3版。
"""

from __future__ import annotations

from pathlib import Path

from harnessix.agent.runtime import AgentRuntime
from harnessix.app_server.server import AgentProtocolServer
from harnessix.app_server.service import AgentApplicationService
from harnessix.models.scripted import FakeProvider
from harnessix.product_ui.app import ProductApp
from harnessix.product_ui.controller import ControllerPhase, ProductController, StartRequest
from harnessix.product_ui.interaction_screens import HelpScreen
from harnessix.product_ui.mcp_notice import mcp_startup_help, mcp_status_segment
from harnessix.product_ui.session import RecoverableAgentSession
from harnessix.product_ui.state_store import ClientStateStore
from harnessix.protocol.contracts import SkippedMcpTool, UnavailableMcpServer
from harnessix.protocol.requests import SQLiteProtocolRequestStore
from harnessix.sdk import InProcessAgentTransport
from harnessix.session.sqlite import SQLiteSessionStore
from tests.helpers import wait_until

_GITHUB = UnavailableMcpServer(server_id="github", reason="mcp_startup_timeout")
_MEMORY = UnavailableMcpServer(server_id="memory", reason="mcp_connection_failed")
_ISSUE = SkippedMcpTool(server_id="github", tool="create_issue", reason="mcp_tool_schema_invalid")
_HUGE = SkippedMcpTool(server_id="github", tool="huge", reason="mcp_tool_definition_invalid")
_NOTE = SkippedMcpTool(server_id="memory", tool="note", reason="mcp_tool_schema_invalid")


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


def test_status_bar_counts_skipped_tools_and_names_a_single_server() -> None:
    assert mcp_status_segment((), (_ISSUE, _HUGE)) == " · MCP github 跳过 2 个工具（F1）"
    assert mcp_status_segment((), (_ISSUE, _NOTE)) == " · MCP 跳过 2 个工具（F1）"
    assert mcp_status_segment((_MEMORY,), (_ISSUE,)) == (
        " · MCP memory 没有启动（F1） · MCP github 跳过 1 个工具（F1）"
    )


def test_help_lists_each_skipped_tool_with_its_reason() -> None:
    help_item = mcp_startup_help((), (_ISSUE, _HUGE))

    assert help_item is not None and help_item.code == "mcp_tools_skipped"
    assert "- github 的 create_issue：参数格式的定义没有通过安全检查" in help_item.cause
    assert "- github 的 huge：工具定义不合规" in help_item.cause
    assert "mcp_tool_schema_invalid" not in help_item.cause
    assert "同一 Server 的其他工具照常可用" in help_item.impact
    assert "升级" in help_item.action


def test_help_lists_at_most_twenty_tools_and_counts_the_rest() -> None:
    many = tuple(
        SkippedMcpTool(server_id="big", tool=f"t{index}", reason="mcp_tool_schema_invalid")
        for index in range(25)
    )
    help_item = mcp_startup_help((), many)

    assert help_item is not None
    assert "- big 的 t19：" in help_item.cause and "t20" not in help_item.cause
    assert help_item.cause.endswith("- 另有 5 个工具")


def test_help_covers_both_unavailable_servers_and_skipped_tools() -> None:
    help_item = mcp_startup_help((_MEMORY,), (_ISSUE,))

    assert help_item is not None and help_item.title == "有 MCP Server 没有启动，也有工具被跳过"
    assert "- memory：启动或握手失败" in help_item.cause
    assert "- github 的 create_issue：" in help_item.cause
    assert "在终端里单独运行它的命令" in help_item.action and "升级" in help_item.action


async def test_handshake_failures_reach_the_status_bar_and_f1(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    requests = SQLiteProtocolRequestStore(sessions.path)
    async with AgentRuntime(sessions, FakeProvider("完成")) as runtime:

        def transport() -> InProcessAgentTransport:
            service = AgentApplicationService(
                runtime, sessions, requests, workspace=workspace.resolve()
            )
            return InProcessAgentTransport(
                AgentProtocolServer(service, unavailable_mcp_servers=(_GITHUB,))
            )

        with ClientStateStore(
            tmp_path / "client", workspace_identity=str(workspace.resolve())
        ) as store:
            controller = ProductController(RecoverableAgentSession(store, transport))
            app = ProductApp(controller, StartRequest(workspace=str(workspace)))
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


async def test_skipped_tools_in_the_handshake_reach_the_status_bar_and_f1(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    requests = SQLiteProtocolRequestStore(sessions.path)
    async with AgentRuntime(sessions, FakeProvider("完成")) as runtime:

        def transport() -> InProcessAgentTransport:
            service = AgentApplicationService(
                runtime, sessions, requests, workspace=workspace.resolve()
            )
            return InProcessAgentTransport(
                AgentProtocolServer(service, skipped_mcp_tools=(_ISSUE, _HUGE))
            )

        with ClientStateStore(
            tmp_path / "client", workspace_identity=str(workspace.resolve())
        ) as store:
            controller = ProductController(RecoverableAgentSession(store, transport))
            app = ProductApp(controller, StartRequest(workspace=str(workspace)))
            async with app.run_test(size=(120, 30)) as pilot:
                await wait_until(lambda: controller.state.phase is ControllerPhase.READY)
                assert controller.state.skipped_mcp_tools == (_ISSUE, _HUGE)
                assert controller.state.unavailable_mcp_servers == ()
                status = app.query_one("#status")
                await wait_until(lambda: "MCP github 跳过 2 个工具（F1）" in str(status.render()))

                await pilot.press("f1")
                await wait_until(lambda: isinstance(app.screen, HelpScreen))
                help_item = app.screen.help_item
                assert help_item is not None and help_item.code == "mcp_tools_skipped"
                assert "github 的 create_issue" in help_item.cause
