"""操作界面时的等待与点击。"""

import asyncio
from collections.abc import Collection

from agentweft.contracts import ModelReply, ModelRequest
from agentweft.testing.models import ScriptedModel
from textual.css.query import NoMatches
from textual.pilot import Pilot
from textual.widgets import Button, Input

from harnessix.product_ui.controller import ProductController, ProductControllerState
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.interactions import PendingApproval, pending_approval
from harnessix.protocol.contracts import PublicTextContent
from tests.helpers import wait_until


class SlowModel:
    """每次回复前先等待一段时间的模型。

    Attributes:
        model: 写好回复的模型。
        delay_s: 等待的秒数。
        called: 是否已经收到请求。
    """

    def __init__(self, model: ScriptedModel, delay_s: float) -> None:
        self.model = model
        self.delay_s = delay_s
        self.called = False

    async def complete(self, request: ModelRequest) -> ModelReply:
        self.called = True
        await asyncio.sleep(self.delay_s)
        return await self.model.complete(request)


def texts(controller: ProductController) -> list[tuple[str, str]]:
    """当前会话中用户与助手的全部正文。"""
    contents = [entry.item.content for entry in controller.state.thread_view.items]
    return [(item.kind, item.text) for item in contents if isinstance(item, PublicTextContent)]


def turn_status(controller: ProductController) -> str | None:
    """当前这一轮的状态。"""
    view = controller.state.thread_view
    return None if view is None or view.current_turn is None else view.current_turn.status


def commands(controller: ProductController) -> int:
    """下一个命令的序号，用来核对有没有发出命令。"""
    return controller._session.client_state().next_command_sequence


async def until_turn(controller: ProductController, *statuses: str) -> ProductControllerState:
    """等待当前这一轮进入其中一个状态。"""
    await wait_until(lambda: turn_status(controller) in statuses)
    return controller.state


async def new_approval(
    controller: ProductController, seen: Collection[object] = ()
) -> PendingApproval:
    """等待下一个没有见过的审批。"""
    async with asyncio.timeout(10):
        while True:
            try:
                pending = pending_approval(controller.state.thread_view)
            except ProductUIError:
                pending = None
            if pending is not None and pending.binding.approval_id not in seen:
                return pending
            await asyncio.sleep(0.02)


async def submit(pilot: Pilot, text: str) -> None:
    """等界面可以输入，用键盘提交一条要求；没有会话时界面会自动新建。"""
    composer = pilot.app.query_one("#composer", Input)
    await wait_until(lambda: not composer.disabled and composer.has_focus)
    await pilot.press(*text, "enter")


async def until_idle(pilot: Pilot, screen: type) -> None:
    """等待弹窗关闭，并且界面处理完它提交的操作。"""
    await wait_until(lambda: not isinstance(pilot.app.screen, screen))
    await wait_until(lambda: not pilot.app._intent_in_flight)


async def click_when_ready(pilot: Pilot, selector: str) -> None:
    """等弹窗按钮完成布局且可用后再点，并确认点击落在按钮上。

    弹窗入栈后 `app.screen` 立即切换，但按钮可能尚未布局，此时点击会落空。
    """

    def ready() -> bool:
        try:
            button = pilot.app.screen.query_one(selector, Button)
        except NoMatches:
            return False
        return not button.disabled and button.region.area > 0

    await wait_until(ready)
    assert await pilot.click(selector), f"点击未落在{selector}上"
