"""文档给出的嵌入示例可以直接使用：引擎与协议都是真实的，只有模型是写好的。"""

import pytest
from agentweft.testing.models import call_tool

from examples.embed_agent import ask


@pytest.mark.parametrize("allowed", [True, False])
async def test_the_program_decides_whether_a_file_is_written(product, model, allowed: bool) -> None:
    model.steps = [call_tool("write_file", file_path="note.txt", content="你好"), "处理完了"]
    asked = []

    def approve(call) -> bool:
        asked.append((call.tool, call.arguments["file_path"]))
        return allowed

    async with product.connected() as client:
        assert await ask(client, product.workspace, "写一个文件", approve) == "处理完了"
    assert asked == [("write_file", "note.txt")]
    assert (product.workspace / "note.txt").exists() == allowed


async def test_an_unfinished_task_says_why(product, model) -> None:
    def unavailable(_request):
        raise RuntimeError("模型不可用")

    model.steps = [unavailable] * 8
    async with product.connected() as client:
        with pytest.raises(RuntimeError, match="任务没有完成"):
            await ask(client, product.workspace, "任意要求", lambda _: False)
