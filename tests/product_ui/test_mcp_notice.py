"""服务端启动时没连上的MCP Server：状态栏提示、F1说明原因与办法（ADR 0127第2版）。"""

from __future__ import annotations

import asyncio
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
from harnessix.protocol.contracts import UnavailableMcpServer
from harnessix.protocol.requests import SQLiteProtocolRequestStore
from harnessix.sdk import InProcessAgentTransport
from harnessix.session.sqlite import SQLiteSessionStore

_GITHUB = UnavailableMcpServer(server_id="github", reason="mcp_startup_timeout")
_MEMORY = UnavailableMcpServer(server_id="memory", reason="mcp_connection_failed")


async def _wait_until(predicate, *, timeout_seconds: float = 10) -> None:
    async with asyncio.timeout(timeout_seconds):
        while not predicate():  # noqa: ASYNC110 - Textual视图没有可订阅完成事件
            await asyncio.sleep(0.02)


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
                await _wait_until(lambda: controller.state.phase is ControllerPhase.READY)
                assert controller.state.unavailable_mcp_servers == (_GITHUB,)
                status = app.query_one("#status")
                await _wait_until(lambda: "MCP github 没有启动（F1）" in str(status.render()))

                await pilot.press("f1")
                await _wait_until(lambda: isinstance(app.screen, HelpScreen))
                help_item = app.screen.help_item
                assert help_item is not None and help_item.code == "mcp_server_unavailable"
                assert "github：120 秒内没有完成启动" in help_item.cause
