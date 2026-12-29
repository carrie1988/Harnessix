"""终端界面中的审批、补充说明、取消与退出。"""

import asyncio
import json

from agentweft.testing.models import call_tool
from textual.widgets import Button, Input, Static

from harnessix.product_ui.app import PRODUCT_QUIT_DEADLINE_SECONDS, ProductApp, action_enabled
from harnessix.product_ui.controller import (
    ControllerPhase,
    CreateThreadIntent,
    ProductControllerState,
    StartRequest,
    SubmitPromptIntent,
)
from harnessix.product_ui.interaction_screens import ApprovalScreen, SteerScreen
from harnessix.product_ui.interactions import active_turn_control
from harnessix.protocol.contracts import TurnCancelParams
from harnessix.sdk import InProcessAgentTransport
from harnessix.sdk.subprocess import SubprocessAgentTransport
from tests.helpers import wait_until
from tests.host.test_turns import GatedModel
from tests.product_ui.driving import (
    click_when_ready,
    commands,
    submit,
    turn_status,
    until_idle,
    until_turn,
)


class _GatedTransport(InProcessAgentTransport):
    """握手要等放行的连接：模拟服务启动慢，例如在逐个启动 MCP 服务。"""

    def __init__(self, server, gate: asyncio.Event, closed: list[str]) -> None:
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


async def test_product_app_completes_approval_modal_flow(product, model, workspace) -> None:
    path = workspace / "a.txt"
    model.steps = [call_tool("write_file", file_path=str(path), content="内容"), "审批后完成"]
    with product.controller() as controller:
        app = product.app(controller)
        async with app.run_test(size=(100, 30)) as pilot:
            await submit(pilot, "write")
            await until_turn(controller, "waiting_approval")
            assert app.query_one("#composer", Input).disabled

            await pilot.press("ctrl+a")
            await wait_until(lambda: isinstance(app.screen, ApprovalScreen))
            assert not app.screen.query_one("#approval-approve", Button).disabled
            await pilot.press("escape")
            await until_idle(pilot, ApprovalScreen)
            # 关闭弹窗不是决定，没有发出命令。
            assert commands(controller) == 3
            assert turn_status(controller) == "waiting_approval"
            assert not path.exists()

            await pilot.press("ctrl+a")
            await wait_until(lambda: isinstance(app.screen, ApprovalScreen))
            await click_when_ready(pilot, "#approval-approve")
            await until_turn(controller, "completed")

            assert path.read_text(encoding="utf-8") == "内容"
            assert commands(controller) == 4


async def test_product_app_quits_with_ctrl_q_while_approval_modal_is_open(
    product, model, workspace
) -> None:
    # 弹窗打开时 Textual 只把按键交给弹窗；退出键必须声明为优先，否则按了没有反应。
    path = workspace / "a.txt"
    model.steps = [call_tool("write_file", file_path=str(path), content="内容"), "审批后完成"]
    with product.controller() as controller:
        app = product.app(controller)
        async with app.run_test(size=(100, 30)) as pilot:
            await submit(pilot, "write")
            await until_turn(controller, "waiting_approval")
            await pilot.press("ctrl+a")
            await wait_until(lambda: isinstance(app.screen, ApprovalScreen))

            await pilot.press("ctrl+q")
            await wait_until(lambda: app.return_value is not None)

        assert app.return_value.clean
        # 退出不等于批准：等待审批的操作没有执行。
        assert not path.exists()


async def test_product_app_shows_the_wait_while_connecting_and_can_quit(product) -> None:
    """服务启动慢时，界面要先画出来并说明在等什么；这期间可以直接退出并回收连接。"""
    gate, closed = asyncio.Event(), []
    note = "正在启动 1 个 MCP Server（slow）"
    connect = lambda: _GatedTransport(product.server(), gate, closed)  # noqa: E731
    with product.controller(connect) as controller:
        request = StartRequest(workspace=str(product.workspace), connecting_note=note)
        app = ProductApp(controller, request)
        # 握手还没有放行，界面已经可以操作。
        async with app.run_test(size=(100, 30)) as pilot:
            await wait_until(lambda: controller.state.phase is ControllerPhase.STARTING)
            await pilot.pause()
            assert "正在连接" in str(app.query_one("#status", Static).render())
            assert note in str(app.query_one("#activity", Static).render())
            assert app.query_one("#composer", Input).disabled
            assert not app.check_action("new_thread", ())
            assert not app.check_action("toggle_auto_accept", ())
            assert app.check_action("quit_product", ())

            await pilot.press("ctrl+q")
            await wait_until(lambda: app.return_value is not None)

    assert app.return_value.clean
    assert controller.state.phase is ControllerPhase.CLOSED
    # 握手途中退出：半握手的连接被关闭，不留下没人回收的服务。
    assert closed


async def test_product_app_becomes_usable_once_a_slow_connection_completes(product) -> None:
    gate, closed = asyncio.Event(), []
    connect = lambda: _GatedTransport(product.server(), gate, closed)  # noqa: E731
    with product.controller(connect) as controller:
        app = product.app(controller)
        async with app.run_test(size=(100, 30)) as pilot:
            await wait_until(lambda: controller.state.phase is ControllerPhase.STARTING)
            gate.set()
            await wait_until(lambda: controller.state.phase is ControllerPhase.READY)
            await pilot.pause()
            assert not app.query_one("#activity", Static).display
            assert "就绪" in str(app.query_one("#status", Static).render())
            assert app.check_action("new_thread", ())
            await pilot.press("ctrl+n")
            await wait_until(lambda: controller.state.selected_thread_id is not None)
            await wait_until(lambda: not app.query_one("#composer", Input).disabled)
            await pilot.press("ctrl+q")
            await wait_until(lambda: app.return_value is not None)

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


async def test_product_app_steers_then_explicitly_cancels_active_turn(launch, model) -> None:
    slow = GatedModel(model)
    async with launch(model=slow) as product:
        with product.controller() as controller:
            app = product.app(controller)
            async with app.run_test(size=(100, 30)) as pilot:
                await submit(pilot, "slow")
                await slow.called.wait()
                await pilot.press("ctrl+s")
                await wait_until(lambda: isinstance(app.screen, SteerScreen))
                await pilot.press("escape")
                await until_idle(pilot, SteerScreen)
                assert commands(controller) == 3

                await pilot.press("ctrl+s")
                await wait_until(lambda: isinstance(app.screen, SteerScreen))
                app.screen.query_one("#steer-text", Input).value = "先运行测试"
                await pilot.press("enter")
                await wait_until(lambda: commands(controller) == 4)
                await wait_until(lambda: not app._intent_in_flight)
                await pilot.press("ctrl+x")
                await until_turn(controller, "cancelled")
                assert commands(controller) == 5


async def test_product_app_rejects_steer_from_stale_modal_without_command(launch, model) -> None:
    slow = GatedModel(model)
    async with launch(model=slow) as product:
        with product.controller() as controller:
            app = product.app(controller)
            async with app.run_test(size=(100, 30)) as pilot:
                await submit(pilot, "slow")
                await slow.called.wait()
                await wait_until(
                    lambda: active_turn_control(controller.state.thread_view) is not None
                )
                binding = active_turn_control(controller.state.thread_view).binding

                await pilot.press("ctrl+s")
                await wait_until(lambda: isinstance(app.screen, SteerScreen))
                # 另一个客户端取消了这一轮。
                await product.service.cancel_turn(
                    TurnCancelParams(
                        thread_id=binding.thread_id, turn_id=binding.turn_id, request_id="other"
                    )
                )
                await until_turn(controller, "cancelled")
                app.screen.query_one("#steer-text", Input).value = "已经过期的补充输入"
                await pilot.press("enter")
                await until_idle(pilot, SteerScreen)

                assert commands(controller) == 3
                assert "turn_control_stale" in str(app.query_one("#status", Static).content)


async def test_product_quit_does_not_send_turn_cancel(launch, model, monkeypatch) -> None:
    methods: list[str] = []

    class Recording(InProcessAgentTransport):
        async def exchange(self, frame: bytes) -> tuple[bytes, ...]:
            methods.append(json.loads(frame)["method"])
            return await super().exchange(frame)

    async with launch(model=GatedModel(model)) as product:
        with product.controller(lambda: Recording(product.server())) as controller:
            app = product.app(controller)
            exits = []
            monkeypatch.setattr(app, "exit", exits.append)
            await controller.start(product.request())
            await controller.dispatch(CreateThreadIntent())
            await controller.dispatch(SubmitPromptIntent("slow"))
            assert active_turn_control(controller.state.thread_view) is not None

            await app._close_and_exit()

            assert len(exits) == 1
            assert exits[0].clean, exits[0].error_code
            assert any(
                binding.key == "ctrl+q" and binding.action == "quit_product"
                for binding in ProductApp.BINDINGS
            )

    assert "turn/start" in methods
    assert "turn/cancel" not in methods
