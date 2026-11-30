"""模型Provider适配：提供确定性Provider脚本用于失败与恢复测试。

脚本Provider按`ModelRequest.step`重放预先写好的事件，不发起网络请求；测试与冒烟场景用它驱动Runtime。
"""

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
    """按 Model Step 重放归一化事件；不发起网络请求，也不执行工具。

    Attributes:
        steps: 每个模型步骤要交出的事件，第 n 个元素对应`step`为 n 的请求；事件是构造时的深拷贝。
        delay_seconds: 每个事件交出之前等待的秒数；0 表示不等待。
        requests: 收到的每个请求的深拷贝，按调用顺序；测试用它检查Runtime发出的请求。
        closed_streams: 已结束（正常结束、出错或被关闭）的`stream`调用次数。
    """

    def __init__(
        self, steps: Sequence[Sequence[ProviderEvent]], *, delay_seconds: float = 0
    ) -> None:
        """记下脚本，并清空请求记录与结束计数。

        Args:
            steps: 每个模型步骤的事件序列；构造时逐个深拷贝，之后修改原序列不影响脚本。
            delay_seconds: 每个事件交出之前等待的秒数，可被取消；默认 0。
        """
        self.steps = tuple(tuple(event.model_copy(deep=True) for event in step) for step in steps)
        self.delay_seconds = delay_seconds
        self.requests: list[ModelRequest] = []
        self.closed_streams = 0

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncGenerator[ProviderEvent, None]:
        """记下请求副本，再按request.step交出对应脚本步骤里各事件的副本。

        Args:
            request: 模型请求；`step`选择脚本步骤。
            cancel: 取消令牌；每个事件交出前与等待期间响应取消。

        Yields:
            脚本步骤里各事件的深拷贝，按脚本顺序。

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
        """构造只有一个步骤的脚本：响应开始、一段正文（一次增量与终值）、正常结束。

        Args:
            text: 回复正文；默认“已完成”。
        """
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
