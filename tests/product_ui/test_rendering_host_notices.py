"""自动提示模型继续时，界面用一行中文交代，不显示成用户的发言，也不显示英文原文。"""

from agentweft.testing.models import ScriptedModel

from harnessix.product_ui.controller import SubmitPromptIntent
from harnessix.product_ui.rendering import transcript_lines
from tests.product_ui.conftest import Product
from tests.product_ui.driving import until_turn


async def test_a_notice_is_shown_as_a_hint(product: Product, model: ScriptedModel) -> None:
    model.steps = ["接下来运行测试。", "已完成"]
    with product.controller() as controller:
        await controller.start(product.request())
        try:
            await controller.dispatch(SubmitPromptIntent("修复这个缺陷"))
            state = await until_turn(controller, "completed")
            shown = [(line.role, line.text) for line in transcript_lines(state.thread_view)]
        finally:
            await controller.close()
    assert shown == [
        ("你", "修复这个缺陷"),
        ("Harnessix", "接下来运行测试。"),
        ("提示", "模型没有做完就停下了，已提示它继续"),
        ("Harnessix", "已完成"),
    ]
