"""用键盘操作整个终端界面。"""

from dataclasses import replace

from textual.widgets import Input, ListView

from harnessix.product_ui.controller import ControllerPhase
from tests.helpers import wait_until
from tests.product_ui.conftest import Product


async def test_composer_takes_focus_whenever_it_becomes_usable(product: Product, model) -> None:
    """只用键盘：首次进入直接输入即开启会话；Turn结束或Ctrl+N后无需切换焦点即可继续输入。"""
    model.steps = ["完成"]
    with product.controller() as controller:
        app = product.app(controller)
        async with app.run_test(size=(100, 30)) as pilot:
            composer = app.query_one("#composer", Input)
            # 首次进入没有会话：直接输入即开启新会话，不必先按Ctrl+N。
            await wait_until(lambda: not composer.disabled and composer.has_focus)
            await pilot.press("h", "i", "enter")
            await wait_until(lambda: len(controller.state.threads) == 1)

            def completed() -> bool:
                view = controller.state.thread_view
                turn = None if view is None else view.current_turn
                return turn is not None and turn.status == "completed"

            await wait_until(completed)
            await wait_until(lambda: not composer.disabled and composer.has_focus)
            await pilot.press("ctrl+n")
            await wait_until(lambda: len(controller.state.threads) == 2)
            await wait_until(lambda: not composer.disabled and composer.has_focus)
            # 输入框自带Ctrl+E（行尾）；界面快捷键优先，输入框有焦点时也能切换自动接受。
            await pilot.press("ctrl+e")
            await wait_until(lambda: controller.state.auto_accept_edits)


async def test_product_app_drives_session_picker_composer_and_resize(
    product: Product, model
) -> None:
    model.steps = ["界面闭环完成"]
    with product.controller() as controller:
        app = product.app(controller)
        async with app.run_test(size=(100, 30)) as pilot:
            # 界面先于连接画出，启动完成前Ctrl+N不可用（按下会被忽略）；慢机器上不等就会丢键。
            await wait_until(lambda: controller.state.phase is ControllerPhase.READY)
            await pilot.press("ctrl+n")
            await wait_until(lambda: len(controller.state.threads) == 1)
            await wait_until(lambda: not app.query_one("#composer", Input).disabled)

            stale = replace(
                controller.state,
                phase=ControllerPhase.STARTING,
                revision=controller.state.revision - 1,
            )
            await app._render_state(stale)
            assert not app.query_one("#composer", Input).disabled

            first_thread = controller.state.selected_thread_id
            app.action_new_thread()
            await wait_until(lambda: len(controller.state.threads) == 2)
            assert controller.state.selected_thread_id != first_thread

            thread_list = app.query_one("#threads", ListView)
            await wait_until(lambda: len(thread_list.children) == 2)
            await wait_until(lambda: not app.query_one("#composer", Input).disabled)
            await pilot.pause()
            assert thread_list.children[1].id == f"thread-{first_thread.hex}"
            thread_list.index = 1
            thread_list.focus()
            await pilot.pause()
            assert thread_list.has_focus and thread_list.index == 1
            await pilot.press("enter")
            await wait_until(lambda: controller.state.selected_thread_id == first_thread)
            await wait_until(lambda: not app.query_one("#composer", Input).disabled)

            composer = app.query_one("#composer", Input)
            composer.focus()
            await pilot.pause()
            assert composer.has_focus
            await pilot.press("h", "e", "l", "l", "o", "enter", "enter")
            try:
                await wait_until(
                    lambda: (
                        controller.state.thread_view is not None
                        and controller.state.thread_view.current_turn is not None
                        and controller.state.thread_view.current_turn.status == "completed"
                    )
                )
            except TimeoutError:
                view = controller.state.thread_view
                turn_status = (
                    None if view is None or view.current_turn is None else view.current_turn.status
                )
                notice = controller.state.last_notice
                raise AssertionError(
                    f"submit_timeout phase={controller.state.phase.value} "
                    f"turn={turn_status} notice={None if notice is None else notice.code} "
                    f"command_sequence={controller._session.client_state().next_command_sequence} "
                    f"intent_in_flight={app._intent_in_flight} "
                    f"composer_disabled={composer.disabled} "
                    f"composer_chars={len(composer.value)} "
                    f"ui_error={app._main_view.error_code}"
                ) from None
            assert controller._session.client_state().next_command_sequence == 4

            await pilot.resize_terminal(50, 20)
            await pilot.pause()
            assert app.size.width == 50 and app.size.height == 20

        assert controller.state.phase is ControllerPhase.CLOSED
