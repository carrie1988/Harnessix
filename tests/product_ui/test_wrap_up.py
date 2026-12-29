"""一键收尾（Ctrl+F）：任务其实已经做完、模型还在自己加验证时，不用打字就能让它总结并结束。"""

import asyncio

import pytest
from agentweft.testing.models import call_tool
from textual.widgets import Input

from harnessix.product_ui.app import action_enabled
from harnessix.product_ui.approval_automation import WRAP_UP_REJECTION_REASON, wrap_up_requested
from harnessix.product_ui.controller import ProductControllerState, ProductIntent
from harnessix.product_ui.interaction_screens import ApprovalScreen, SteerScreen
from harnessix.product_ui.interactions import (
    LoadApprovalEvidenceIntent,
    SteerTurnIntent,
    active_turn_control,
)
from harnessix.product_ui.turn_pacing import WRAP_UP_MESSAGE
from harnessix.protocol.contracts import PublicApprovalRequestContent
from tests.helpers import wait_until
from tests.product_ui.driving import SlowModel, submit, texts, turn_status, until_turn

_SUMMARY = "已完成：总结如下。"


async def test_wrap_up_key_sends_the_fixed_note_without_a_dialog(launch, model) -> None:
    model.steps = ["我再检查一遍着色器。", _SUMMARY]
    async with launch(model=SlowModel(model, 0.8)) as product:
        with product.controller() as controller:
            app = product.app(controller)
            async with app.run_test(size=(120, 30)) as pilot:
                await wait_until(lambda: not app.query_one("#composer", Input).disabled)
                # 没有任务在运行时这个键不可用，也不显示在底部快捷键栏。
                assert not app.check_action("wrap_up_turn", ())
                await submit(pilot, "go")
                await until_turn(controller, "preparing_context", "calling_model")
                assert app.check_action("wrap_up_turn", ())
                await pilot.press("ctrl+f")
                await wait_until(lambda: not app._intent_in_flight)
                assert not isinstance(app.screen, SteerScreen)
                await until_turn(controller, "completed")

                # 收尾说明作为用户的补充输入进入本轮，模型在下一步看到它并给出总结。
                assert ("user_message", WRAP_UP_MESSAGE) in texts(controller)
                assert texts(controller)[-1] == ("assistant_message", _SUMMARY)
    assert len(model.requests) == 2


@pytest.fixture
async def waiting(product, model, workspace):
    """一个已经发出任务、第一个调用正在等审批的终端界面；结束时核对审批已按收尾规则拒绝。"""
    path = workspace / "a.txt"
    model.steps = [call_tool("write_file", file_path=str(path), content="内容"), _SUMMARY]
    with product.controller() as controller:
        app = product.app(controller)
        async with app.run_test(size=(120, 30)) as pilot:
            await submit(pilot, "go")
            await until_turn(controller, "waiting_approval")
            yield app, pilot
            await until_turn(controller, "completed")
            assert not isinstance(app.screen, ApprovalScreen)
            contents = [entry.item.content for entry in controller.state.thread_view.items]
            decisions = [
                (item.decision.outcome, item.decision.reason)
                for item in contents
                if isinstance(item, PublicApprovalRequestContent) and item.decision
            ]
            assert decisions == [("rejected", WRAP_UP_REJECTION_REASON)]
            assert ("user_message", WRAP_UP_MESSAGE) in texts(controller)
            assert texts(controller)[-1] == ("assistant_message", _SUMMARY)
    assert not path.exists()


async def test_wrap_up_rejects_an_approval_still_waiting_for_its_dialog(waiting) -> None:
    """Ctrl+F时调用已经提出、正在等审批而窗口还没弹出（Beta Issue #4，发布会话Windows真机3/3）。

    此前窗口照常弹出、批准后命令照样执行；现在这条审批直接被拒绝，不再弹窗，模型以总结结束。
    """
    app, pilot = waiting
    # 审批窗口要等AUTO_PROMPT_DELAY_SECONDS才弹出，这之前按下Ctrl+F。
    assert not isinstance(app.screen, ApprovalScreen)
    await pilot.press("ctrl+f")
    await wait_until(lambda: turn_status(app.controller) != "waiting_approval")
    assert not isinstance(app.screen, ApprovalScreen)


async def _dialog_opened(app) -> None:
    """等窗口控件挂载完：屏幕先切换、控件随后挂载（0.10.0b50 CI曾在这之间查询）。"""
    await wait_until(
        lambda: (
            isinstance(app.screen, ApprovalScreen) and bool(app.screen.query("#approval-reason"))
        )
    )


async def test_wrap_up_from_inside_the_approval_dialog(waiting) -> None:
    """审批窗口已经自动弹出时按Ctrl+F（ADR 0148第5版，发布会话Windows真机0.10.0b46：3次中2次）。

    主界面的Ctrl+F在窗口打开时停用，此前按键落到原因输入框（删除右侧单词）或按钮上，收尾悄悄丢失，
    窗口里批准后命令照样执行。现在窗口关闭，本轮收尾，这条审批按收尾规则拒绝，命令不执行。
    """
    app, pilot = waiting
    await _dialog_opened(app)
    # 最容易吞键的位置：焦点在原因输入框里。
    app.screen.query_one("#approval-reason", Input).focus()
    await pilot.pause()
    await pilot.press("ctrl+f")


async def test_an_open_approval_dialog_closes_once_wrap_up_rejects_its_approval(waiting) -> None:
    """收尾说明在窗口弹出之后才到达界面（发布会话Windows真机0.10.0b58/b59，5次中4次窗口在收尾后仍在屏幕上）。

    此前这条审批已按收尾拒绝、本轮已在总结，窗口却一直留在屏幕上请用户批准。
    现在窗口所对应的审批不再等用户决定时，窗口自己关闭，不产生审批结果。
    """
    app, _ = waiting
    await _dialog_opened(app)
    control = active_turn_control(app.controller.state.thread_view)
    # 与Ctrl+F发出的是同一条说明；绕过窗口直接发送，相当于它在窗口弹出之后才到达界面。
    await app.controller.dispatch(SteerTurnIntent(control.binding, WRAP_UP_MESSAGE))
    await wait_until(lambda: not isinstance(app.screen, ApprovalScreen))


async def test_wrap_up_pressed_while_the_dialog_is_being_prepared_is_not_lost(
    waiting, monkeypatch: pytest.MonkeyPatch
) -> None:
    """自动弹窗正在读取审批证据、窗口还没出现时按Ctrl+F。

    此前主界面的交互门闩已被这次准备占用，按键被悄悄丢掉，随后窗口照常弹出等用户批准。
    现在收尾照常送出，窗口不再弹出，这条审批按收尾规则拒绝。
    """
    app, pilot = waiting
    controller = app.controller
    loading, release = asyncio.Event(), asyncio.Event()
    dispatch = controller.dispatch

    async def slow_evidence(intent: ProductIntent) -> None:
        if isinstance(intent, LoadApprovalEvidenceIntent):
            loading.set()
            await release.wait()
        await dispatch(intent)

    monkeypatch.setattr(controller, "dispatch", slow_evidence)
    async with asyncio.timeout(10):
        await loading.wait()
    assert app._intent_in_flight
    assert not isinstance(app.screen, ApprovalScreen)
    await pilot.press("ctrl+f")
    await wait_until(lambda: wrap_up_requested(controller.state.thread_view))
    release.set()


def test_wrap_up_is_a_main_screen_action_hidden_behind_dialogs() -> None:
    idle = ProductControllerState()
    assert not action_enabled("wrap_up_turn", idle, modal_open=False)
    assert not action_enabled("wrap_up_turn", idle, modal_open=True)
