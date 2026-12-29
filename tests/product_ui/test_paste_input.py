"""多行粘贴不再只剩第一行（Beta Issue #19）。

0.10.0b32 Windows（ConPTY，bracketed paste）：把三行文本粘贴进输入框，只插入第一行，其余静默丢弃；
Textual的单行Input对粘贴只取`splitlines()[0]`，三个平台的终端都一样。现在多行粘贴显示为一个标记，提交时还原原文。
"""

from __future__ import annotations

from uuid import uuid4

from textual import events
from textual.app import App, ComposeResult
from textual.widgets import Input

from harnessix.product_ui.interaction_screens import SteerScreen
from harnessix.product_ui.interactions import ActiveTurnControl, TurnBinding
from harnessix.product_ui.paste_input import PasteAwareInput, clear_input
from tests.helpers import wait_until
from tests.product_ui.driving import until_turn

ISSUE = "HARNESSIX-FIRST-LINE\r\nHARNESSIX-SECOND-LINE\r\nHARNESSIX-THIRD-LINE"
EXPECTED = "HARNESSIX-FIRST-LINE\nHARNESSIX-SECOND-LINE\nHARNESSIX-THIRD-LINE"


class _Host(App[None]):
    def compose(self) -> ComposeResult:
        yield PasteAwareInput(id="field")


async def _paste(pilot, widget: Input, text: str) -> None:  # type: ignore[no-untyped-def]
    widget.post_message(events.Paste(text))
    await pilot.pause()


async def test_a_multi_line_paste_keeps_every_line() -> None:
    app = _Host()
    async with app.run_test() as pilot:
        field = app.query_one(PasteAwareInput)
        field.focus()
        field.value = "请修复："
        field.cursor_position = len(field.value)
        await _paste(pilot, field, ISSUE)
        assert field.value == "请修复：[粘贴的文本 #1：3 行]"
        assert field.full_value == "请修复：" + EXPECTED
        # 单行粘贴照旧直接插入。
        await _paste(pilot, field, " 谢谢")
        assert field.full_value == "请修复：" + EXPECTED + " 谢谢"


async def test_two_pastes_are_numbered_and_a_deleted_one_is_dropped() -> None:
    app = _Host()
    async with app.run_test() as pilot:
        field = app.query_one(PasteAwareInput)
        field.focus()
        await _paste(pilot, field, "a\nb")
        await _paste(pilot, field, "c\nd\ne\n")
        assert field.value == "[粘贴的文本 #1：2 行][粘贴的文本 #2：3 行]"
        assert field.full_value == "a\nbc\nd\ne\n"
        field.value = field.value.replace("[粘贴的文本 #1：2 行]", "")
        assert field.full_value == "c\nd\ne\n"
        clear_input(field)
        assert field.value == "" and field.full_value == ""


async def test_the_task_box_sends_the_whole_paste_to_the_agent(product, model) -> None:
    """真实的产品界面：粘贴三行后按Enter，Agent收到的用户消息是完整的三行。"""
    model.steps = ["好的"]
    with product.controller() as controller:
        app = product.app(controller)
        async with app.run_test(size=(120, 30)) as pilot:
            composer = app.query_one("#composer", PasteAwareInput)
            await wait_until(lambda: not composer.disabled)
            composer.focus()
            await _paste(pilot, composer, ISSUE)
            assert composer.value == "[粘贴的文本 #1：3 行]"
            await pilot.press("enter")
            await wait_until(lambda: bool(model.requests))
            await wait_until(lambda: composer.value == "")
            await until_turn(controller, "completed")
    sent = [m["content"] for m in model.requests[0].messages if m["role"] == "user"]
    assert EXPECTED in str(sent[-1]).replace("\\n", "\n")


async def test_the_steer_dialog_sends_the_whole_paste() -> None:
    control = ActiveTurnControl(
        TurnBinding(uuid4(), uuid4()), status="calling_model", can_cancel=True, can_steer=True
    )
    app: App[None] = App()
    results: list[str | None] = []
    async with app.run_test(size=(80, 24)) as pilot:
        screen = SteerScreen(control)
        await app.push_screen(screen, callback=results.append)
        field = screen.query_one("#steer-text", PasteAwareInput)
        field.focus()
        await _paste(pilot, field, ISSUE)
        await pilot.press("enter")
        await pilot.pause()
    assert results == [EXPECTED]
