"""交互会话的计时提醒：运行满一段时间后询问是否继续，无人回应时暂停。"""

from uuid import uuid4

import pytest
from textual.widgets import Button

from harnessix.product_ui import turn_pacing
from harnessix.product_ui.app import ProductApp
from harnessix.product_ui.interaction_screens import CheckpointScreen
from harnessix.product_ui.turn_budget import (
    PRODUCT_TURN_BUDGET,
    interactive_turn_budget,
    turn_budget_for,
)
from harnessix.product_ui.turn_checkpoint import (
    CHECKPOINT_SECONDS,
    CONTINUE_PROMPT,
    INTERACTIVE_TIMEOUT_SECONDS,
    WRAP_UP_PROMPT,
    ActiveTimeMeter,
)
from harnessix.product_ui.turn_pacing import WRAP_UP_MESSAGE
from tests.helpers import wait_until
from tests.product_ui.driving import (
    SlowModel,
    click_when_ready,
    submit,
    texts,
    turn_status,
    until_turn,
)


def test_only_running_time_counts_towards_the_checkpoint() -> None:
    meter, turn = ActiveTimeMeter(limit=60.0), uuid4()
    meter.observe(turn, "calling_model", 0.0)
    meter.observe(turn, "executing_tools", 20.0)
    meter.observe(turn, "waiting_approval", 30.0)
    # 等了用户十分钟：这段不计。
    meter.observe(turn, "executing_tools", 630.0)
    meter.observe(turn, "calling_model", 640.0)
    assert meter.active == 40.0 and not meter.due
    meter.observe(turn, "waiting_input", 665.0)
    meter.observe(turn, "completed", 900.0)
    # 界面暂时没有会话视图：不计时，也不清零。
    meter.observe(None, None, 1000.0)
    assert meter.active == 65.0 and meter.due
    meter.restart()
    assert meter.active == 0.0 and not meter.due


def test_a_new_turn_starts_counting_from_zero() -> None:
    meter, first, second = ActiveTimeMeter(limit=60.0), uuid4(), uuid4()
    meter.observe(first, "calling_model", 0.0)
    meter.observe(first, "calling_model", 50.0)
    meter.observe(second, "calling_model", 55.0)
    meter.observe(second, "calling_model", 70.0)
    assert meter.active == 15.0 and not meter.due


def test_interactive_turns_leave_the_time_limit_to_the_checkpoint() -> None:
    assert CHECKPOINT_SECONDS == 3600.0
    for pricing, visible in (("free", False), ("unknown", True), ("unknown", False)):
        assert (
            interactive_turn_budget(pricing, cost_visible=visible).timeout_seconds
            == INTERACTIVE_TIMEOUT_SECONDS
        )
    # 无人值守（exec）保持原来的一小时。
    assert PRODUCT_TURN_BUDGET.timeout_seconds == 3600.0
    assert turn_budget_for("free").timeout_seconds == 3600.0


@pytest.fixture
def quick_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """把60分钟缩到半秒、定时器缩到0.1秒，其余逻辑与产品相同。"""
    monkeypatch.setattr(turn_pacing, "CHECKPOINT_TICK_SECONDS", 0.1)
    monkeypatch.setattr(turn_pacing, "ActiveTimeMeter", lambda: ActiveTimeMeter(limit=0.5))


@pytest.fixture
def quick_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    """询问后很快就算作无人回应。须写在 `asked` 之前，询问出现后再改没有作用。"""
    monkeypatch.setattr(ProductApp, "checkpoint_pause_seconds", 0.4)


@pytest.fixture
async def asked(launch, model, quick_checkpoint):
    """提交一条要求并等到询问出现，返回界面与模型。"""
    slow = SlowModel(model, 3.0)
    async with launch(model=slow) as product:
        with product.controller() as controller:
            app = product.app(controller)
            async with app.run_test(size=(120, 30)) as pilot:
                await submit(pilot, "go")
                await wait_until(lambda: isinstance(app.screen, CheckpointScreen))
                yield app, pilot, slow


async def test_answering_continue_in_time_leaves_the_task_untouched(asked, model) -> None:
    app, pilot, _ = asked
    model.steps = ["做完了。"]
    await click_when_ready(pilot, "#checkpoint-continue")
    await wait_until(lambda: not isinstance(app.screen, CheckpointScreen))
    # 只测这一次询问：任务还要运行一会儿，不再按半秒一次询问。
    app.pacing_meter.limit = CHECKPOINT_SECONDS
    await until_turn(app.controller, "completed")
    # 同一轮正常完成：没有取消、没有新的一轮、没有额外的用户消息。
    assert texts(app.controller) == [("user_message", "go"), ("assistant_message", "做完了。")]
    assert len(model.requests) == 1


async def test_the_question_closes_by_itself_when_the_task_finishes_first(asked, model) -> None:
    app, _, _ = asked
    model.steps = ["做完了。"]
    # 用户没有选择，任务自己做完了：询问不再占着屏幕，也不把已完成的任务当成暂停。
    await wait_until(lambda: not isinstance(app.screen, CheckpointScreen))
    assert turn_status(app.controller) == "completed"
    assert texts(app.controller) == [("user_message", "go"), ("assistant_message", "做完了。")]
    assert len(model.requests) == 1


async def test_wrap_up_choice_sends_the_wrap_up_note_into_the_running_turn(asked, model) -> None:
    app, pilot, slow = asked
    model.steps = ["我再检查一遍。", "总结：已完成。"]
    # 在模型开始回复之后才发出说明，它要到下一次请求才能读到。
    await wait_until(lambda: slow.called)
    await click_when_ready(pilot, "#checkpoint-wrap-up")
    slow.delay_s = 0
    await until_turn(app.controller, "completed")
    assert ("user_message", WRAP_UP_MESSAGE) in texts(app.controller)
    assert texts(app.controller)[-1] == ("assistant_message", "总结：已完成。")


@pytest.mark.parametrize(
    ("button", "prompt"),
    [("#checkpoint-continue", CONTINUE_PROMPT), ("#checkpoint-wrap-up", WRAP_UP_PROMPT)],
)
async def test_an_unanswered_checkpoint_pauses_and_the_choice_starts_a_new_turn(
    quick_pause, asked, model, button, prompt
) -> None:
    app, pilot, slow = asked
    screen = app.screen
    app.pacing_meter.limit = CHECKPOINT_SECONDS
    # 没有人回应：本轮被暂停，询问仍然开着。
    await wait_until(lambda: screen.paused and turn_status(app.controller) == "cancelled")
    assert isinstance(app.screen, CheckpointScreen)
    model.steps, slow.delay_s = ["接着做完了。"], 0
    await click_when_ready(pilot, button)
    await until_turn(app.controller, "completed")
    assert ("user_message", prompt) in texts(app.controller)
    assert texts(app.controller)[-1] == ("assistant_message", "接着做完了。")


async def test_stop_after_a_pause_leaves_the_task_stopped(quick_pause, asked, model) -> None:
    app, pilot, _ = asked
    screen = app.screen
    await wait_until(lambda: screen.paused and turn_status(app.controller) == "cancelled")
    assert screen.query_one("#checkpoint-stop", Button) is not None
    await pilot.press("escape")
    await wait_until(lambda: not isinstance(app.screen, CheckpointScreen))
    await pilot.pause(0.5)
    assert turn_status(app.controller) == "cancelled"
    assert [kind for kind, _ in texts(app.controller)].count("user_message") == 1
    assert model.requests == []


async def test_a_checkpoint_tick_while_the_app_shuts_down_is_ignored(product, model) -> None:
    """0.10.0b23主线CI实测：退出时界面已全部移除，定时器又触发一次，取最上层界面抛出IndexError。"""
    model.steps = ["做完了。"]
    with product.controller() as controller:
        app = product.app(controller)
        async with app.run_test(size=(120, 30)) as pilot:
            await submit(pilot, "go")
            await until_turn(controller, "completed")
    assert app.screen_stack == []
    app._tick_checkpoint()
