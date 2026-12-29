"""终端界面出错后的恢复：会话打不开后界面仍可操作、启动失败后Ctrl+R能重连、F1说明当前的错误。"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from uuid import UUID

import pytest

from harnessix.product_ui.controller import (
    ControllerPhase,
    CreateThreadIntent,
    ProductController,
    ReconnectIntent,
    SelectThreadIntent,
)
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.interaction_screens import HelpScreen
from harnessix.product_ui.session import ConnectionPhase
from harnessix.sdk import InProcessAgentTransport
from tests.helpers import wait_until


@dataclass(slots=True)
class _Faults:
    """注入的服务端故障：某个会话的历史整页被拒（非连接类错误）、前几次启动连接失败。"""

    unreadable_thread: UUID | None = None
    failed_starts: int = 0
    starts: int = 0


class _FaultyTransport:
    def __init__(self, inner: InProcessAgentTransport, faults: _Faults) -> None:
        self._inner = inner
        self._faults = faults

    async def exchange(self, frame: bytes) -> tuple[bytes, ...]:
        request = json.loads(frame)
        thread = self._faults.unreadable_thread
        if (
            thread is not None
            and request["method"] == "events/replay"
            and request["params"]["threadId"] == str(thread)
        ):
            # 单个历史事件仍超过公开数据保护上限：页长减半到1仍被拒时如实报错。
            error = {
                "code": -32000,
                "message": "事件页超限",
                "data": {"code": "public_output_limit"},
            }
            response = {"jsonrpc": "2.0", "id": request["id"], "error": error}
            return (json.dumps(response, separators=(",", ":")).encode() + b"\n",)
        return await self._inner.exchange(frame)

    async def notify(self, frame: bytes) -> None:
        await self._inner.notify(frame)

    async def close(self) -> None:
        await self._inner.close()


@pytest.fixture
def faults() -> _Faults:
    """注入的故障，由各用例填写。"""
    return _Faults()


@pytest.fixture
def unstable(product, faults: _Faults) -> Callable[[], AbstractContextManager[ProductController]]:
    """打开控制器的函数，它的连接会按 `faults` 出错。"""

    def connect() -> _FaultyTransport:
        faults.starts += 1
        if faults.starts <= faults.failed_starts:
            raise OSError("Agent Server 启动失败（注入）")
        return _FaultyTransport(product.transport(), faults)

    return lambda: product.controller(connect)


async def test_a_session_that_cannot_be_opened_leaves_the_ui_usable(
    product, unstable, faults
) -> None:
    """B1：打开会话时服务端拒绝了历史（非连接类错误），此前连接停在HYDRATING，之后每个操作都报
    connection_not_ready，状态又不是“连接中断”，Ctrl+R也不出现，只能退出。"""
    with unstable() as controller:
        await controller.start(product.request())
        await controller.dispatch(CreateThreadIntent())
        first = controller.state.selected_thread_id
        await controller.dispatch(CreateThreadIntent())
        second = controller.state.selected_thread_id
        assert first is not None and second is not None and first != second

        faults.unreadable_thread = first
        with pytest.raises(ProductUIError) as failed:
            await controller.dispatch(SelectThreadIntent(first))
        assert failed.value.code == "public_output_limit"

        # 连接本身没坏：界面仍就绪，可以换一个会话、新建会话。
        assert controller._session.connection.phase is ConnectionPhase.READY
        assert controller.state.phase is ControllerPhase.READY
        await controller.dispatch(SelectThreadIntent(second))
        assert controller.state.selected_thread_id == second
        await controller.dispatch(CreateThreadIntent())
        assert len(controller.state.threads) == 3
        report = await controller.close(deadline_seconds=5)
        assert report.clean


async def test_reconnect_after_a_failed_start_opens_the_saved_session(
    product, unstable, faults
) -> None:
    """B2：启动时连接失败，界面提示“连接中断，按 Ctrl+R 重新连接”，
    此前按下后必然报controller_not_ready。"""
    with unstable() as first:
        await first.start(product.request())
        await first.dispatch(CreateThreadIntent())
        saved = first.state.selected_thread_id
        assert saved is not None
        await first.close(deadline_seconds=5)

    faults.failed_starts = faults.starts + 1
    with unstable() as controller:
        with pytest.raises(ProductUIError) as failed:
            await controller.start(product.request())
        assert failed.value.code == "connection_start_failed"
        assert controller.state.phase is ControllerPhase.BROKEN

        await controller.dispatch(ReconnectIntent())

        # 重连按启动的规则恢复上次选中的会话。
        assert controller.state.phase is ControllerPhase.READY
        assert controller.state.selected_thread_id == saved
        assert controller.state.thread_view is not None
        assert controller.state.last_notice is None
        report = await controller.close(deadline_seconds=5)
        assert report.clean and report.processed_intents == 1


async def test_only_reconnect_is_accepted_before_the_first_successful_start(
    product, unstable, faults
) -> None:
    faults.failed_starts = 2
    with unstable() as controller:
        with pytest.raises(ProductUIError):
            await controller.start(product.request())
        with pytest.raises(ProductUIError) as refused:
            await controller.dispatch(CreateThreadIntent())
        assert refused.value.code == "controller_not_ready"
        # 第二次启动仍失败：保持“连接中断”，Ctrl+R仍可用。
        with pytest.raises(ProductUIError) as again:
            await controller.dispatch(ReconnectIntent())
        assert again.value.code == "connection_start_failed"
        assert controller.state.phase is ControllerPhase.BROKEN
        await controller.dispatch(ReconnectIntent())
        assert controller.state.phase is ControllerPhase.READY
        await controller.close(deadline_seconds=5)


async def test_ctrl_r_in_the_real_app_recovers_from_a_failed_start(
    product, unstable, faults
) -> None:
    faults.failed_starts = 1
    with unstable() as controller:
        app = product.app(controller)
        async with app.run_test(size=(100, 30)) as pilot:
            await wait_until(lambda: controller.state.phase is ControllerPhase.BROKEN)
            await pilot.press("ctrl+r")
            await wait_until(lambda: controller.state.phase is ControllerPhase.READY)
            assert app._main_view.error_code is None


async def test_f1_explains_the_error_on_screen_not_an_old_one(product, unstable, faults) -> None:
    """B3：F1一直显示第一次操作出错时的帮助，即使那条错误早已不在屏幕上、之后一切正常。"""
    with unstable() as controller:
        app = product.app(controller)
        async with app.run_test(size=(100, 30)) as pilot:
            await wait_until(lambda: controller.state.phase is ControllerPhase.READY)
            await app._dispatch(CreateThreadIntent())
            first = controller.state.selected_thread_id
            await app._dispatch(CreateThreadIntent())
            second = controller.state.selected_thread_id
            assert first is not None and second is not None

            faults.unreadable_thread = first
            await app._dispatch(SelectThreadIntent(first))
            await pilot.press("f1")
            await wait_until(lambda: isinstance(app.screen, HelpScreen))
            shown = app.screen
            assert isinstance(shown, HelpScreen) and shown.help_item is not None
            await pilot.press("escape")
            await wait_until(lambda: not isinstance(app.screen, HelpScreen))

            # 换到能打开的会话后，屏幕上已没有错误：F1显示使用说明。
            await app._dispatch(SelectThreadIntent(second))
            assert controller.state.last_notice is None
            await pilot.press("f1")
            await wait_until(lambda: isinstance(app.screen, HelpScreen))
            shown = app.screen
            assert isinstance(shown, HelpScreen) and shown.help_item is None
            await pilot.press("escape")
