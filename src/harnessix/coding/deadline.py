"""一轮对话的执行时长上限。等待用户审批的时间不计入。"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager

from agentweft.contracts import AgentWeftError, ErrorCode, Phase


class Deadline:
    """可以暂停的执行时限。"""

    def __init__(self, seconds: float) -> None:
        """指定时长。

        Args:
            seconds: 执行时长上限。
        """
        self._seconds = seconds
        self._timeout = asyncio.timeout(None)

    @asynccontextmanager
    async def enforced(self) -> AsyncIterator[None]:
        """开始计时，超过上限时中止其中的代码。

        Yields:
            没有值。

        Raises:
            AgentWeftError: 超过时长上限。
        """
        try:
            async with asyncio.timeout(self._seconds) as self._timeout:
                yield
        except TimeoutError:
            if not self._timeout.expired():
                raise
            message = f"执行时长达到上限 {self._seconds:g} 秒"
            raise AgentWeftError(ErrorCode.DEADLINE_EXCEEDED, message, phase=Phase.RESULT) from None

    @contextmanager
    def paused(self) -> Iterator[None]:
        """暂停计时。不能嵌套，同一时间只能有一处暂停。

        Yields:
            没有值，在其中等待用户。
        """
        loop, due_at = asyncio.get_running_loop(), self._timeout.when()
        left_s = due_at - loop.time() if due_at is not None else None
        self._timeout.reschedule(None)
        try:
            yield
        finally:
            if left_s is not None:
                self._timeout.reschedule(loop.time() + left_s)
