"""模型思考时实时显示思考内容，回复后不再显示。"""

import asyncio
import json
from collections.abc import AsyncIterator

import httpx2
from agentweft.adapters.langchain_models import LangChainModel

from harnessix.coding.compatible_chat import CompatibleChat
from harnessix.product_ui.rendering import transcript_lines
from tests.helpers import wait_until
from tests.product_ui.driving import submit, until_turn


class _ThinkingService(httpx2.AsyncByteStream):
    """先推送思考内容，然后停住，直到测试放行才给出回复。"""

    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _chunk({"reasoning_content": "先看看用户要什么。\n"})
        yield _chunk({"reasoning_content": "拓扑排序可以用 Kahn 算法。"})
        await self.release.wait()
        yield _chunk({"content": "好的"}, finish="stop") + b"data: [DONE]\n\n"


def _chunk(delta: dict[str, str], finish: str | None = None) -> bytes:
    choice = {"index": 0, "delta": delta, "finish_reason": finish}
    body = {"id": "1", "object": "chat.completion.chunk", "created": 0, "model": "m"}
    return f"data: {json.dumps(body | {'choices': [choice]})}\n\n".encode()


async def test_reasoning_shows_while_thinking_and_disappears_after(launch) -> None:
    service = _ThinkingService()
    headers = {"content-type": "text/event-stream"}
    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(
            lambda _: httpx2.Response(200, stream=service, headers=headers)
        )
    )
    chat = CompatibleChat(
        model="m", api_key="k", base_url="http://model/v1", http_async_client=client
    )
    async with launch(model=LangChainModel(lambda _: chat)) as product:
        with product.controller() as controller:

            def lines() -> list[tuple[str, str]]:
                view = controller.state.thread_view
                return [(line.role, line.text) for line in transcript_lines(view)] if view else []

            app = product.app(controller)
            async with app.run_test(size=(100, 30)) as pilot:
                await submit(pilot, "hi")
                expected = ("思考", "先看看用户要什么。 拓扑排序可以用 Kahn 算法。")
                await wait_until(lambda: expected in lines())
                service.release.set()
                await until_turn(controller, "completed")
                await wait_until(lambda: all(role != "思考" for role, _ in lines()))
                assert ("Harnessix", "好的") in lines()
