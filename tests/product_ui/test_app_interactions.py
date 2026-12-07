from __future__ import annotations

import asyncio
import json
from pathlib import Path
from time import monotonic

import pytest
from textual.css.query import NoMatches
from textual.pilot import Pilot
from textual.widgets import Button, Input, Static

from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.runtime_options import RuntimeOptions
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.app_server.server import AgentProtocolServer
from harnessix.app_server.service import AgentApplicationService
from harnessix.models.contracts import ResponseCompleted, ResponseStarted, ToolCallCompleted
from harnessix.models.scripted import ScriptedProvider
from harnessix.product_ui.app import PRODUCT_QUIT_DEADLINE_SECONDS, ProductApp, action_enabled
from harnessix.product_ui.controller import (
    ControllerPhase,
    CreateThreadIntent,
    ProductController,
    ProductControllerState,
    StartRequest,
    SubmitPromptIntent,
)
from harnessix.product_ui.interaction_screens import ApprovalScreen, QuestionScreen, SteerScreen
from harnessix.product_ui.interactions import active_turn_control
from harnessix.product_ui.session import RecoverableAgentSession
from harnessix.product_ui.state_store import ClientStateStore
from harnessix.protocol.requests import SQLiteProtocolRequestStore
from harnessix.sdk import InProcessAgentTransport
from harnessix.sdk.subprocess import SubprocessAgentTransport
from harnessix.session.sqlite import SQLiteSessionStore
from tests.agent.helpers import RecordingTools, answer, tool_step


class _RecordingTransport(InProcessAgentTransport):
    def __init__(self, server: AgentProtocolServer, methods: list[str]) -> None:
        super().__init__(server)
        self._methods = methods

    async def exchange(self, frame: bytes) -> tuple[bytes, ...]:
        wire = json.loads(frame)
        self._methods.append(wire["method"])
        return await super().exchange(frame)


class _GatedTransport(InProcessAgentTransport):
    """握手要等`gate`放行的Transport：模拟Agent Server启动慢（例如在逐个启动MCP Server）。"""

    def __init__(self, server: AgentProtocolServer, gate: asyncio.Event, closed: list[str]) -> None:
        super().__init__(server)
        self._gate = gate
        self._closed = closed

    async def exchange(self, frame: bytes) -> tuple[bytes, ...]:
        if json.loads(frame)["method"] == "initialize":
            await self._gate.wait()
        return await super().exchange(frame)

    async def close(self) -> None:
        self._closed.append("closed")
        await super().close()


def test_product_quit_budget_covers_transport_shutdown() -> None:
    transport = SubprocessAgentTransport(("unused-agent-server",))
    assert PRODUCT_QUIT_DEADLINE_SECONDS > (
        transport.graceful_shutdown_timeout_seconds + transport.terminate_timeout_seconds
    )


async def _wait_until(predicate, *, timeout_seconds: float = 10) -> None:
    async with asyncio.timeout(timeout_seconds):
        while not predicate():  # noqa: ASYNC110 - Textual状态由后台Controller更新
            await asyncio.sleep(0.02)


async def _click_when_ready(pilot: Pilot, selector: str) -> None:
    """等弹窗按钮完成布局且可用后再点，并确认点击落在按钮上。

    弹窗入栈后app.screen立即切换，但按钮可能尚未布局（region为空），此时点击按空区域计算坐标而落空，
    测试只会在后续等待里超时（CI py3.13负载下复现）。
    """

    def ready() -> bool:
        try:
            button = pilot.app.screen.query_one(selector, Button)
        except NoMatches:
            return False
        return not button.disabled and button.region.area > 0

    await _wait_until(ready)
    assert await pilot.click(selector), f"点击未落在{selector}上"


def _turn_status(controller: ProductController) -> str | None:
    view = controller.state.thread_view
    return None if view is None or view.current_turn is None else view.current_turn.status


async def test_product_app_completes_approval_modal_flow(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    requests = SQLiteProtocolRequestStore(sessions.path)
    tools = RecordingTools(approval=True)
    provider = ScriptedProvider([tool_step("test.read"), answer("审批后完成")])
    async with AgentRuntime(sessions, provider, ToolGateway(direct=tools)) as runtime:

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
                await _wait_until(lambda: controller.state.phase is ControllerPhase.READY)
                await pilot.press("ctrl+n")
                await _wait_until(lambda: controller.state.selected_thread_id is not None)
                composer = app.query_one("#composer", Input)
                await _wait_until(lambda: not composer.disabled)
                composer.focus()
                await pilot.press("r", "e", "a", "d", "enter")
                try:
                    await _wait_until(lambda: _turn_status(controller) == "waiting_approval")
                except TimeoutError:
                    notice = controller.state.last_notice
                    raise AssertionError(
                        f"approval_submit_timeout phase={controller.state.phase.value} "
                        f"turn={_turn_status(controller)} "
                        f"notice={None if notice is None else notice.code} "
                        f"command_sequence={store.state().next_command_sequence} "
                        f"intent_in_flight={app._intent_in_flight} "
                        f"composer_disabled={composer.disabled} "
                        f"composer_chars={len(composer.value)} "
                        f"ui_error={app._main_view.error_code}"
                    ) from None
                assert composer.disabled

                await pilot.press("ctrl+a")
                await _wait_until(lambda: isinstance(app.screen, ApprovalScreen))
                screen = app.screen
                assert isinstance(screen, ApprovalScreen)
                assert not screen.query_one("#approval-approve", Button).disabled
                await pilot.press("escape")
                await _wait_until(lambda: not isinstance(app.screen, ApprovalScreen))
                await _wait_until(lambda: not app._intent_in_flight)
                assert store.state().next_command_sequence == 3
                assert _turn_status(controller) == "waiting_approval"

                await pilot.press("ctrl+a")
                await _wait_until(lambda: isinstance(app.screen, ApprovalScreen))
                await _click_when_ready(pilot, "#approval-approve")
                await _wait_until(lambda: _turn_status(controller) == "completed")

                assert len(tools.calls) == 1
                assert store.state().next_command_sequence == 4


async def test_product_app_quits_with_ctrl_q_while_approval_modal_is_open(tmp_path: Path) -> None:
    # 弹窗打开时 Textual 只把按键交给弹窗；退出键必须声明为优先，否则按了没有反应。
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    requests = SQLiteProtocolRequestStore(sessions.path)
    tools = RecordingTools(approval=True)
    provider = ScriptedProvider([tool_step("test.read"), answer("审批后完成")])
    async with AgentRuntime(sessions, provider, ToolGateway(direct=tools)) as runtime:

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
                await _wait_until(lambda: controller.state.phase is ControllerPhase.READY)
                await pilot.press("ctrl+n")
                await _wait_until(lambda: controller.state.selected_thread_id is not None)
                composer = app.query_one("#composer", Input)
                await _wait_until(lambda: not composer.disabled)
                composer.focus()
                await pilot.press("r", "e", "a", "d", "enter")
                await _wait_until(lambda: _turn_status(controller) == "waiting_approval")
                await pilot.press("ctrl+a")
                await _wait_until(lambda: isinstance(app.screen, ApprovalScreen))

                await pilot.press("ctrl+q")
                await _wait_until(lambda: app.return_value is not None)

            assert app.return_value.clean
            # 退出不等于批准：等待审批的操作没有执行。
            assert tools.calls == []


async def test_product_app_shows_the_wait_while_connecting_and_can_quit(tmp_path: Path) -> None:
    """MCP端到端测试P4：Agent Server启动慢时终端一片空白，直到连接完成才画出界面。

    界面要先画出来并说明在等什么；这期间新建会话还用不了，Ctrl+Q可以直接退出并回收连接。
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    requests = SQLiteProtocolRequestStore(sessions.path)
    gate, closed = asyncio.Event(), []
    async with AgentRuntime(
        sessions, ScriptedProvider([]), ToolGateway(direct=RecordingTools())
    ) as runtime:

        def transport() -> InProcessAgentTransport:
            service = AgentApplicationService(
                runtime, sessions, requests, workspace=workspace.resolve()
            )
            return _GatedTransport(AgentProtocolServer(service), gate, closed)

        with ClientStateStore(
            tmp_path / "client", workspace_identity=str(workspace.resolve())
        ) as store:
            note = "正在启动 1 个 MCP Server（slow）"
            controller = ProductController(RecoverableAgentSession(store, transport))
            request = StartRequest(workspace=str(workspace), connecting_note=note)
            app = ProductApp(controller, request)
            # 握手还没有放行，界面已经可以操作：此前`run_test`要等连接完成才返回。
            async with app.run_test(size=(100, 30)) as pilot:
                await _wait_until(lambda: controller.state.phase is ControllerPhase.STARTING)
                await pilot.pause()
                assert "正在连接" in str(app.query_one("#status", Static).render())
                assert note in str(app.query_one("#activity", Static).render())
                assert app.query_one("#composer", Input).disabled
                assert not app.check_action("new_thread", ())
                assert not app.check_action("toggle_auto_accept", ())
                assert app.check_action("quit_product", ())

                await pilot.press("ctrl+q")
                await _wait_until(lambda: app.return_value is not None)

    assert app.return_value.clean
    assert controller.state.phase is ControllerPhase.CLOSED
    # 握手途中退出：半握手的连接被关闭，不留下没人回收的Agent Server。
    assert closed


async def test_product_app_becomes_usable_once_a_slow_connection_completes(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    requests = SQLiteProtocolRequestStore(sessions.path)
    gate, closed = asyncio.Event(), []
    async with AgentRuntime(
        sessions, ScriptedProvider([]), ToolGateway(direct=RecordingTools())
    ) as runtime:

        def transport() -> InProcessAgentTransport:
            service = AgentApplicationService(
                runtime, sessions, requests, workspace=workspace.resolve()
            )
            return _GatedTransport(AgentProtocolServer(service), gate, closed)

        with ClientStateStore(
            tmp_path / "client", workspace_identity=str(workspace.resolve())
        ) as store:
            controller = ProductController(RecoverableAgentSession(store, transport))
            app = ProductApp(controller, StartRequest(workspace=str(workspace)))
            async with app.run_test(size=(100, 30)) as pilot:
                await _wait_until(lambda: controller.state.phase is ControllerPhase.STARTING)
                gate.set()
                await _wait_until(lambda: controller.state.phase is ControllerPhase.READY)
                await pilot.pause()
                assert not app.query_one("#activity", Static).display
                assert "就绪" in str(app.query_one("#status", Static).render())
                assert app.check_action("new_thread", ())
                await pilot.press("ctrl+n")
                await _wait_until(lambda: controller.state.selected_thread_id is not None)
                await _wait_until(lambda: not app.query_one("#composer", Input).disabled)
                await pilot.press("ctrl+q")
                await _wait_until(lambda: app.return_value is not None)

    assert app.return_value.clean


def test_only_quit_stays_available_while_a_modal_is_open() -> None:
    # 弹窗打开期间同一时刻只允许这一个交互；快捷键栏只留下仍然有效的退出键。
    state = ProductControllerState(phase=ControllerPhase.READY)

    assert action_enabled("quit_product", state, modal_open=True)
    for action in ("new_thread", "error_help"):
        assert action_enabled(action, state, modal_open=False)
        assert not action_enabled(action, state, modal_open=True)
    quit_binding = next(binding for binding in ProductApp.BINDINGS if binding.key == "ctrl+q")
    assert quit_binding.priority


async def test_product_app_answers_question_from_dedicated_modal(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    requests = SQLiteProtocolRequestStore(sessions.path)
    provider = ScriptedProvider(
        [
            [
                ResponseStarted(response_id="question"),
                ToolCallCompleted(
                    call_id="ask",
                    tool="ask_user",
                    arguments={"question": "选择环境", "options": ["测试", "生产"]},
                ),
                ResponseCompleted(finish_reason="tool_calls"),
            ],
            answer("问题已处理"),
        ]
    )
    async with AgentRuntime(
        sessions, provider, options=RuntimeOptions(questions_enabled=True)
    ) as runtime:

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
                await _wait_until(lambda: controller.state.phase is ControllerPhase.READY)
                await pilot.press("ctrl+n")
                await _wait_until(lambda: controller.state.selected_thread_id is not None)
                composer = app.query_one("#composer", Input)
                await _wait_until(lambda: not composer.disabled)
                composer.focus()
                await pilot.press("q", "enter")
                await _wait_until(lambda: _turn_status(controller) == "waiting_input")
                await _wait_until(
                    lambda: "等待你回答（Ctrl+U）" in str(app.query_one("#status", Static).content)
                )

                status = str(app.query_one("#status", Static).content)
                assert status.startswith("等待你回答（Ctrl+U）")
                assert " · 本轮 0/" in status and " tokens · " in status
                # 状态栏只说“费用未知”，不显示内部原因码。
                assert "费用未知" in status and "price_not_exposed" not in status

                await pilot.press("ctrl+u")
                await _wait_until(lambda: isinstance(app.screen, QuestionScreen))
                await pilot.press("escape")
                await _wait_until(lambda: not isinstance(app.screen, QuestionScreen))
                await _wait_until(lambda: not app._intent_in_flight)
                assert store.state().next_command_sequence == 3
                assert _turn_status(controller) == "waiting_input"

                await pilot.press("ctrl+u")
                await _wait_until(lambda: isinstance(app.screen, QuestionScreen))
                question = app.screen
                assert isinstance(question, QuestionScreen)
                question.query_one("#question-answer", Input).value = "2"
                await pilot.press("enter")
                await _wait_until(lambda: _turn_status(controller) == "completed")
                assert store.state().next_command_sequence == 4


async def test_product_app_steers_then_explicitly_cancels_active_turn(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    requests = SQLiteProtocolRequestStore(sessions.path)
    provider = ScriptedProvider(
        [[ResponseStarted(response_id="slow"), ResponseCompleted()]],
        delay_seconds=10,
    )
    async with AgentRuntime(sessions, provider) as runtime:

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
                await _wait_until(lambda: controller.state.phase is ControllerPhase.READY)
                await pilot.press("ctrl+n")
                await _wait_until(lambda: controller.state.selected_thread_id is not None)
                composer = app.query_one("#composer", Input)
                await _wait_until(lambda: not composer.disabled)
                composer.focus()
                await pilot.press("s", "l", "o", "w", "enter")
                await _wait_until(
                    lambda: (
                        _turn_status(controller)
                        in {"accepted", "preparing_context", "calling_model"}
                    )
                )
                await pilot.press("ctrl+s")
                await _wait_until(lambda: isinstance(app.screen, SteerScreen))
                await pilot.press("escape")
                await _wait_until(lambda: not isinstance(app.screen, SteerScreen))
                await _wait_until(lambda: not app._intent_in_flight)
                assert store.state().next_command_sequence == 3

                await pilot.press("ctrl+s")
                await _wait_until(lambda: isinstance(app.screen, SteerScreen))
                steer = app.screen
                assert isinstance(steer, SteerScreen)
                steer.query_one("#steer-text", Input).value = "先运行测试"
                await pilot.press("enter")
                await _wait_until(lambda: store.state().next_command_sequence == 4)
                await _wait_until(lambda: not app._intent_in_flight)
                await pilot.press("ctrl+x")
                await _wait_until(lambda: _turn_status(controller) == "cancelled")
                assert store.state().next_command_sequence == 5


async def test_product_app_rejects_steer_from_stale_modal_without_command(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    requests = SQLiteProtocolRequestStore(sessions.path)
    provider = ScriptedProvider(
        [[ResponseStarted(response_id="slow"), ResponseCompleted()]],
        delay_seconds=10,
    )
    async with AgentRuntime(sessions, provider) as runtime:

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
                await _wait_until(lambda: controller.state.phase is ControllerPhase.READY)
                await pilot.press("ctrl+n")
                await _wait_until(lambda: controller.state.selected_thread_id is not None)
                composer = app.query_one("#composer", Input)
                await _wait_until(lambda: not composer.disabled)
                composer.focus()
                await pilot.press("s", "l", "o", "w", "enter")
                await _wait_until(
                    lambda: active_turn_control(controller.state.thread_view) is not None
                )
                control = active_turn_control(controller.state.thread_view)
                assert control is not None

                await pilot.press("ctrl+s")
                await _wait_until(lambda: isinstance(app.screen, SteerScreen))
                await runtime.cancel(control.binding.thread_id, control.binding.turn_id)
                await _wait_until(lambda: _turn_status(controller) == "cancelled")
                screen = app.screen
                assert isinstance(screen, SteerScreen)
                screen.query_one("#steer-text", Input).value = "已经过期的补充输入"
                await pilot.press("enter")
                await _wait_until(lambda: not isinstance(app.screen, SteerScreen))
                await _wait_until(lambda: not app._intent_in_flight)

                assert store.state().next_command_sequence == 3
                assert "turn_control_stale" in str(app.query_one("#status", Static).content)


async def test_product_quit_does_not_send_turn_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    requests = SQLiteProtocolRequestStore(sessions.path)
    provider = ScriptedProvider(
        [[ResponseStarted(response_id="slow"), ResponseCompleted()]],
        delay_seconds=10,
    )
    methods: list[str] = []
    async with AgentRuntime(sessions, provider) as runtime:

        def transport() -> InProcessAgentTransport:
            return _RecordingTransport(
                AgentProtocolServer(
                    AgentApplicationService(
                        runtime,
                        sessions,
                        requests,
                        workspace=workspace.resolve(),
                    )
                ),
                methods,
            )

        with ClientStateStore(
            tmp_path / "client",
            workspace_identity=str(workspace.resolve()),
        ) as store:
            controller = ProductController(RecoverableAgentSession(store, transport))
            app = ProductApp(controller, StartRequest(workspace=str(workspace)))
            exits = []
            monkeypatch.setattr(app, "exit", exits.append)
            await controller.start(StartRequest(workspace=str(workspace)))
            await controller.dispatch(CreateThreadIntent())
            await controller.dispatch(SubmitPromptIntent("slow"))
            assert active_turn_control(controller.state.thread_view) is not None

            close_started = monotonic()
            await app._close_and_exit()
            close_elapsed = monotonic() - close_started

            assert len(exits) == 1
            assert exits[0].clean, f"code={exits[0].error_code} elapsed_seconds={close_elapsed:.3f}"
            assert any(
                binding.key == "ctrl+q" and binding.action == "quit_product"
                for binding in ProductApp.BINDINGS
            )

    assert "turn/start" in methods
    assert "turn/cancel" not in methods
