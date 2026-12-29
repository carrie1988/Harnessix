"""一次模型调用的实时预览：思考文字、回复正文与生成进度。"""

import asyncio
from contextvars import ContextVar
from typing import Final
from uuid import UUID

from harnessix.coding.desk import Desk
from harnessix.protocol.contracts import PublicItemDelta
from harnessix.protocol.live_streams import (
    GenerationCounts,
    compaction_progress_item_id,
    generation_progress_item_id,
    reasoning_item_id,
)

# 思考预览的字节上限；思考可以很长，界面只需要看到开头部分。
_MAX_REASONING_BYTES: Final = 64 * 1024
# 两次生成进度之间的最短间隔，秒。
_INTERVAL_S: Final = 1.0
# 正在进行的模型调用；不需要预览的调用（例如子 Agent）为 None。模型适配层由此得知向哪里推送。
current_preview: ContextVar[Preview | None] = ContextVar("harnessix_preview", default=None)


class Preview:
    """把一次模型调用收到的片段推送给客户端。"""

    def __init__(self, desk: Desk, thread_id: UUID, turn_id: UUID, step: int, reply: UUID) -> None:
        """指定推送的位置。

        Args:
            desk: 进程内登记处。
            thread_id: 会话。
            turn_id: 一轮对话。
            step: 模型调用的序号。
            reply: 回复正文写入记录时使用的编号，界面据此用完整内容替换预览。
        """
        self._desk = desk
        self._thread_id, self._turn_id, self._step = thread_id, turn_id, step
        self._reply = reply
        self._counts = GenerationCounts()
        self._sequences: dict[UUID, int] = {}
        self._reasoned = 0
        self._timer: asyncio.TimerHandle | None = None
        self._shown_at = float("-inf")

    def reasoning(self, text: str) -> None:
        """收到思考文字。

        Args:
            text: 新增的文字。
        """
        size = _size(text)
        if self._reasoned + size <= _MAX_REASONING_BYTES:
            self._reasoned += size
            self._show(reasoning_item_id(self._turn_id, self._step), text)
        self._advance(self._counts._replace(reasoning=self._counts.reasoning + size))

    def text(self, text: str) -> None:
        """收到回复正文。

        Args:
            text: 新增的文字。
        """
        self._show(self._reply, text)
        self._advance(self._counts._replace(text=self._counts.text + _size(text)))

    def arguments(self, tool: str | None, text: str) -> None:
        """收到工具参数。

        Args:
            tool: 工具名，只有参数的第一个片段带有。
            text: 新增的参数文字。
        """
        size = self._counts.arguments + _size(text)
        self._advance(self._counts._replace(arguments=size, tool=tool or self._counts.tool))

    def retrying(self, failure: str) -> None:
        """一次尝试失败，即将重试。

        Args:
            failure: 失败类别，见 `live_streams.FAILURE_KINDS`。
        """
        self._counts = GenerationCounts(attempt=self._counts.attempt + 1, failure=failure)
        self._report()

    def compacting(self) -> None:
        """这次模型调用用于压缩上下文。"""
        item = compaction_progress_item_id(self._turn_id, self._step)
        self._show(item, GenerationCounts().line())

    def close(self) -> None:
        """模型调用结束，不再推送进度。"""
        if self._timer:
            self._timer.cancel()
            self._timer = None

    def _advance(self, counts: GenerationCounts) -> None:
        """更新进度，按最短间隔推送。

        Args:
            counts: 新的进度。
        """
        self._counts = counts
        loop = asyncio.get_running_loop()
        wait_s = self._shown_at + _INTERVAL_S - loop.time()
        if wait_s <= 0:
            self._report()
        elif self._timer is None:
            self._timer = loop.call_later(wait_s, self._report)

    def _report(self) -> None:
        """立即推送当前进度。"""
        self.close()
        self._shown_at = asyncio.get_running_loop().time()
        self._show(generation_progress_item_id(self._turn_id, self._step), self._counts.line())

    def _show(self, item_id: UUID, text: str) -> None:
        """推送一个片段。

        Args:
            item_id: 片段所属的流。
            text: 内容。
        """
        if not text:
            return
        self._sequences[item_id] = self._sequences.get(item_id, 0) + 1
        self._desk.show(
            PublicItemDelta(
                thread_id=self._thread_id,
                turn_id=self._turn_id,
                item_id=item_id,
                model_step=self._step,
                stream_sequence=self._sequences[item_id],
                delta=text,
            )
        )


def _size(text: str) -> int:
    """计算文字编码后的字节数。

    Args:
        text: 文字，可能含有不能编码的字符。

    Returns:
        字节数。
    """
    return len(text.encode("utf-8", "replace"))
