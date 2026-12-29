"""自动给模型的提示：没做完就停下时，界面用一行中文交代；只是说明现状的不显示。"""

import subprocess
from pathlib import Path

import pytest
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


@pytest.fixture
def changed_repository(workspace: Path) -> None:
    """工作区是有未提交改动的仓库。"""
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    (workspace / "a.txt").touch()


@pytest.mark.usefixtures("changed_repository")
async def test_facts_told_to_the_model_are_not_shown(
    product: Product, model: ScriptedModel
) -> None:
    model.steps = ["看完了"]
    with product.controller() as controller:
        await controller.start(product.request())
        try:
            await controller.dispatch(SubmitPromptIntent("看看"))
            state = await until_turn(controller, "completed")
            shown = [(line.role, line.text) for line in transcript_lines(state.thread_view)]
        finally:
            await controller.close()
    assert "?? a.txt" in str(model.requests[0].messages)
    assert shown == [("你", "看看"), ("Harnessix", "看完了")]
