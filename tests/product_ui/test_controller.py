"""控制器：依次执行操作、重新连接、取消等待与限时关闭。"""

import asyncio

import pytest

from harnessix.product_ui.controller import (
    ControllerPhase,
    CreateThreadIntent,
    ReconnectIntent,
    SubmitPromptIntent,
)
from harnessix.product_ui.errors import ProductUIError
from harnessix.protocol.contracts import PublicTextContent
from tests.product_ui.driving import commands, until_turn


async def test_controller_serializes_create_submit_and_explicit_reconnect(product, model) -> None:
    model.steps = ["控制器闭环完成"]
    with product.controller() as controller:
        started = await controller.start(product.request())
        assert started.phase is ControllerPhase.READY
        assert started.threads == () and started.selected_thread_id is None

        await controller.dispatch(CreateThreadIntent())
        thread_id = controller.state.selected_thread_id
        assert thread_id is not None
        assert len(controller.state.threads) == 1

        await controller.dispatch(SubmitPromptIntent("完成控制器测试"))
        completed = await until_turn(controller, "completed")
        texts = [
            item.item.content.text
            for item in completed.thread_view.items
            if isinstance(item.item.content, PublicTextContent)
        ]
        assert "完成控制器测试" in texts
        assert "控制器闭环完成" in texts

        await controller.dispatch(ReconnectIntent())
        assert controller.state.connection_generation == 2
        assert controller.state.selected_thread_id == thread_id
        assert controller.state.thread_view is not None
        assert commands(controller) == 3

        report = await controller.close(deadline_seconds=2)
        assert report.clean and report.processed_intents == 3
        assert controller._session.client_state().clean_shutdown


async def test_controller_rejects_invalid_prompt_without_consuming_command(product) -> None:
    with product.controller() as controller:
        await controller.start(product.request())
        await controller.dispatch(CreateThreadIntent())
        before = commands(controller)

        with pytest.raises(ProductUIError) as error:
            await controller.dispatch(SubmitPromptIntent("   "))

        assert error.value.code == "controller_prompt_invalid"
        assert commands(controller) == before
        assert controller.state.phase is ControllerPhase.READY
        assert controller.state.last_notice.code == "controller_prompt_invalid"
        await controller.close(deadline_seconds=2)


async def test_controller_caller_cancellation_does_not_cancel_accepted_intent(
    product, monkeypatch
) -> None:
    with product.controller() as controller:
        await controller.start(product.request())
        entered, release = asyncio.Event(), asyncio.Event()
        execute_prepared = controller._session.execute_prepared

        async def delayed(command, operation):
            entered.set()
            await release.wait()
            return await execute_prepared(command, operation)

        monkeypatch.setattr(controller._session, "execute_prepared", delayed)
        waiter = asyncio.create_task(controller.dispatch(CreateThreadIntent()))
        await asyncio.wait_for(entered.wait(), timeout=1)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()

        async with asyncio.timeout(10):
            while controller.state.selected_thread_id is None:
                await controller.next_update()
        assert commands(controller) == 2
        await controller.close(deadline_seconds=2)


async def test_controller_close_timeout_reports_unknown_without_reusing_command(
    product, monkeypatch
) -> None:
    with product.controller() as controller:
        await controller.start(product.request())
        entered = asyncio.Event()

        async def blocked(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(controller._session, "execute_prepared", blocked)
        waiter = asyncio.create_task(controller.dispatch(CreateThreadIntent()))
        await asyncio.wait_for(entered.wait(), timeout=1)

        report = await controller.close(deadline_seconds=0.01)

        with pytest.raises(ProductUIError) as error:
            await waiter
        assert error.value.code == "controller_operation_unknown"
        assert report.error_code == "controller_close_timeout" and not report.clean
        assert commands(controller) == 2
        assert await controller.close(deadline_seconds=1) == report
