"""模型Provider适配：提供确定性Provider脚本用于失败与恢复测试。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Sequence

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.models.contracts import (
    ModelRequest,
    ProviderEvent,
    ResponseCompleted,
    ResponseStarted,
    TextCompleted,
    TextDelta,
    TextStarted,
)


class ScriptedProvider:
    """按 Model Step 重放归一化事件；不发起网络请求，也不执行工具。"""

    def __init__(
        self, steps: Sequence[Sequence[ProviderEvent]], *, delay_seconds: float = 0
    ) -> None:
        self.steps = tuple(tuple(event.model_copy(deep=True) for event in step) for step in steps)
        self.delay_seconds = delay_seconds
        self.requests: list[ModelRequest] = []
        self.closed_streams = 0

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncGenerator[ProviderEvent, None]:
        """记下请求副本，再按request.step交出对应脚本步骤里各事件的副本。

        Raises:
            KernelError: `script_exhausted`，脚本没有这个步骤。
            TurnCancelled: 被取消。
        """
        self.requests.append(request.model_copy(deep=True))
        try:
            if request.step > len(self.steps):
                raise KernelError("script_exhausted", "Scripted Provider 没有对应模型步骤")
            for event in self.steps[request.step - 1]:
                cancel.checkpoint()
                if self.delay_seconds:
                    await cancel.run(asyncio.sleep(self.delay_seconds))
                yield event.model_copy(deep=True)
        finally:
            self.closed_streams += 1


class FakeProvider(ScriptedProvider):
    """只有一个步骤、以一段固定文本正常结束的脚本Provider。"""

    def __init__(self, text: str = "已完成") -> None:
        super().__init__(
            [
                [
                    ResponseStarted(response_id="fake-response"),
                    TextStarted(content_id="answer"),
                    TextDelta(content_id="answer", delta=text),
                    TextCompleted(content_id="answer", text=text),
                    ResponseCompleted(),
                ]
            ]
        )
