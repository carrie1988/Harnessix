"""公共增量属于哪一条流：思考预览复用正文增量通道，靠由轮次与步骤派生的条目身份区分。"""

from __future__ import annotations

from harnessix.agent.reasoning_preview import reasoning_item_id
from harnessix.protocol.contracts import PublicItemDelta


def is_reasoning_delta(delta: PublicItemDelta) -> bool:
    """判断一条公开增量是模型的思考预览而不是助手正文；思考预览没有对应的持久Item。

    Args:
        delta: `events/next`返回的一条实时增量。

    Returns:
        `delta.item_id`等于由`delta.turn_id`与`delta.model_step`派生的思考预览身份（
        `reasoning_item_id`）时返回真；其他增量（助手正文、生成进度、压缩进度）返回假。
    """
    return delta.item_id == reasoning_item_id(delta.turn_id, delta.model_step)
