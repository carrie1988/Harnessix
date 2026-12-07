from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

from textual.widgets import Input, ListView

from harnessix.agent.runtime import AgentRuntime
from harnessix.app_server.server import AgentProtocolServer
from harnessix.app_server.service import AgentApplicationService
from harnessix.models.scripted import FakeProvider
from harnessix.product_ui.app import ProductApp
from harnessix.product_ui.controller import ControllerPhase, ProductController, StartRequest
from harnessix.product_ui.session import RecoverableAgentSession
from harnessix.product_ui.state_store import ClientStateStore
from harnessix.protocol.requests import SQLiteProtocolRequestStore
from harnessix.sdk import InProcessAgentTransport
from harnessix.session.sqlite import SQLiteSessionStore


async def _wait_until(predicate, *, timeout_seconds: float = 10) -> None:
    async with asyncio.timeout(timeout_seconds):
        while not predicate():  # noqa: ASYNC110 - Textual视图没有可订阅完成事件
            await asyncio.sleep(0.02)


async def test_composer_takes_focus_whenever_it_becomes_usable(tmp_path: Path) -> None:
    """只用键盘：首次进入直接输入即开启会话；Turn结束或Ctrl+N后无需切换焦点即可继续输入。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    requests = SQLiteProtocolRequestStore(sessions.path)
    async with AgentRuntime(sessions, FakeProvider("完成")) as runtime:

        def transport() -> InProcessAgentTransport:
            return InProcessAgentTransport(
                AgentProtocolServer(
                    AgentApplicationService(
                        runtime, sessions, requests, workspace=workspace.resolve()
                    )
                )
            )

        with ClientStateStore(
            tmp_path / "client", workspace_identity=str(workspace.resolve())
        ) as store:
            controller = ProductController(RecoverableAgentSession(store, transport))
            app = ProductApp(controller, StartRequest(workspace=str(workspace)))
            async with app.run_test(size=(100, 30)) as pilot:
                composer = app.query_one("#composer", Input)
                # 首次进入没有会话：直接输入即开启新会话，不必先按Ctrl+N。
                await _wait_until(lambda: not composer.disabled and composer.has_focus)
                await pilot.press("h", "i", "enter")
                await _wait_until(lambda: len(controller.state.threads) == 1)

                def completed() -> bool:
                    view = controller.state.thread_view
                    turn = None if view is None else view.current_turn
                    return turn is not None and turn.status == "completed"

                await _wait_until(completed)
                await _wait_until(lambda: not composer.disabled and composer.has_focus)
                await pilot.press("ctrl+n")
                await _wait_until(lambda: len(controller.state.threads) == 2)
                await _wait_until(lambda: not composer.disabled and composer.has_focus)
                # 输入框自带Ctrl+E（行尾）；界面快捷键优先，输入框有焦点时也能切换自动接受。
                await pilot.press("ctrl+e")
                await _wait_until(lambda: controller.state.auto_accept_edits)


async def test_product_app_drives_session_picker_composer_and_resize(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    requests = SQLiteProtocolRequestStore(sessions.path)
    async with AgentRuntime(sessions, FakeProvider("界面闭环完成")) as runtime:

        def transport() -> InProcessAgentTransport:
            return InProcessAgentTransport(
                AgentProtocolServer(
                    AgentApplicationService(
                        runtime,
                        sessions,
                        requests,
                        workspace=workspace.resolve(),
                    )
                )
            )

        with ClientStateStore(
            tmp_path / "client",
            workspace_identity=str(workspace.resolve()),
        ) as store:
            controller = ProductController(RecoverableAgentSession(store, transport))
            app = ProductApp(controller, StartRequest(workspace=str(workspace)))
            async with app.run_test(size=(100, 30)) as pilot:
                # 界面先于连接画出，启动完成前Ctrl+N不可用（按下会被忽略）；慢机器上不等就会丢键。
                await _wait_until(lambda: controller.state.phase is ControllerPhase.READY)
                await pilot.press("ctrl+n")
                await _wait_until(lambda: len(controller.state.threads) == 1)
                await _wait_until(lambda: not app.query_one("#composer", Input).disabled)

                stale = replace(
                    controller.state,
                    phase=ControllerPhase.STARTING,
                    revision=controller.state.revision - 1,
                )
                await app._render_state(stale)
                assert not app.query_one("#composer", Input).disabled

                first_thread = controller.state.selected_thread_id
                app.action_new_thread()
                await _wait_until(lambda: len(controller.state.threads) == 2)
                assert controller.state.selected_thread_id != first_thread

                thread_list = app.query_one("#threads", ListView)
                await _wait_until(lambda: len(thread_list.children) == 2)
                await _wait_until(lambda: not app.query_one("#composer", Input).disabled)
                await pilot.pause()
                assert thread_list.children[1].id == f"thread-{first_thread.hex}"
                thread_list.index = 1
                thread_list.focus()
                await pilot.pause()
                assert thread_list.has_focus and thread_list.index == 1
                await pilot.press("enter")
                await _wait_until(lambda: controller.state.selected_thread_id == first_thread)
                await _wait_until(lambda: not app.query_one("#composer", Input).disabled)

                composer = app.query_one("#composer", Input)
                composer.focus()
                await pilot.pause()
                assert composer.has_focus
                await pilot.press("h", "e", "l", "l", "o", "enter", "enter")
                try:
                    await _wait_until(
                        lambda: (
                            controller.state.thread_view is not None
                            and controller.state.thread_view.current_turn is not None
                            and controller.state.thread_view.current_turn.status == "completed"
                        )
                    )
                except TimeoutError:
                    view = controller.state.thread_view
                    turn_status = (
                        None
                        if view is None or view.current_turn is None
                        else view.current_turn.status
                    )
                    notice = controller.state.last_notice
                    raise AssertionError(
                        f"submit_timeout phase={controller.state.phase.value} "
                        f"turn={turn_status} notice={None if notice is None else notice.code} "
                        f"command_sequence={store.state().next_command_sequence} "
                        f"intent_in_flight={app._intent_in_flight} "
                        f"composer_disabled={composer.disabled} "
                        f"composer_chars={len(composer.value)} "
                        f"ui_error={app._main_view.error_code}"
                    ) from None
                assert store.state().next_command_sequence == 4

                await pilot.resize_terminal(50, 20)
                await pilot.pause()
                assert app.size.width == 50 and app.size.height == 20

            assert controller.state.phase is ControllerPhase.CLOSED
