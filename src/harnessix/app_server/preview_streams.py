"""客户端声明的预览流：思考预览与生成进度都复用正文Delta通道，按条目身份区分。

没有声明某一种预览流的客户端不会收到它——这样的客户端会把思考内容或进度行当成助手正文显示。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from harnessix.agent.generation_progress import (
    compaction_progress_item_id,
    generation_progress_item_id,
)
from harnessix.agent.reasoning_preview import reasoning_item_id
from harnessix.protocol.contracts import EventsNextResult


@dataclass(frozen=True, slots=True)
class PreviewStreams:
    """握手时确定的预览流开关；两种都只在客户端同时开启item_deltas时生效。"""

    # 为真时把思考预览增量交给客户端；只有客户端同时声明了`item_deltas`与`reasoning_deltas`才为真。
    reasoning: bool = False
    # 为真时把生成进度与压缩进度增量交给客户端；
    # 只有客户端同时声明了`item_deltas`与`generation_progress`才为真。
    progress: bool = False

    def visible(self, page: EventsNextResult) -> EventsNextResult:
        """去掉客户端没有声明的预览流增量；正文增量与其余内容原样返回。

        按身份识别预览增量：思考预览、生成进度、压缩进度各有由`turn_id`与`model_step`派生的固定
        `item_id`。

        Args:
            page: `events/next`的结果页。

        Returns:
            没有需要去掉的增量时原样返回`page`；否则返回只替换了`deltas`的副本。
        """

        hidden = [
            identity
            for wanted, identity in (
                (self.reasoning, reasoning_item_id),
                (self.progress, generation_progress_item_id),
                (self.progress, compaction_progress_item_id),
            )
            if not wanted
        ]
        kept = tuple(
            delta
            for delta in page.deltas
            if all(
                delta.item_id != identity(delta.turn_id, delta.model_step) for identity in hidden
            )
        )
        return page if kept == page.deltas else page.model_copy(update={"deltas": kept})


# 没有声明任何预览流：握手之前与未声明的连接都用它。
NO_PREVIEWS: Final = PreviewStreams()
