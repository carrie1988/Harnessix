"""实时预览流：不写入记录、只在进行中显示的思考文字、生成进度与压缩进度。

服务端与各客户端都按本模块推导流的编号、读写进度行，两边因此不需要另外协商。
"""

from __future__ import annotations

from typing import Final, NamedTuple
from uuid import UUID, uuid5

from harnessix.protocol.contracts import PublicItemDelta

# 失败原因的显示类别：网络、限流、服务端错误与其他。
FAILURE_KINDS: Final = frozenset({"network", "rate_limit", "server", "other"})
# 进度行中表示“没有”的占位符。
_NONE: Final = "-"


def reasoning_item_id(turn_id: UUID, model_step: int) -> UUID:
    """推导思考预览流的编号。

    Args:
        turn_id: 所属的一轮对话。
        model_step: 模型调用的序号，从 1 开始。

    Returns:
        流的编号。
    """
    return uuid5(turn_id, f"harnessix.reasoning-preview/v1:{model_step}")


def generation_progress_item_id(turn_id: UUID, model_step: int) -> UUID:
    """推导生成进度流的编号。

    Args:
        turn_id: 所属的一轮对话。
        model_step: 模型调用的序号，从 1 开始。

    Returns:
        流的编号。
    """
    return uuid5(turn_id, f"harnessix.generation-progress/v1:{model_step}")


def compaction_progress_item_id(turn_id: UUID, model_step: int) -> UUID:
    """推导上下文压缩进度流的编号。

    Args:
        turn_id: 所属的一轮对话。
        model_step: 模型调用的序号，从 1 开始。

    Returns:
        流的编号。
    """
    return uuid5(turn_id, f"harnessix.compaction-progress/v1:{model_step}")


def is_reasoning_delta(delta: PublicItemDelta) -> bool:
    """判断一个片段是否为思考预览。

    Args:
        delta: 实时片段。

    Returns:
        属于思考预览流时为 True。
    """
    return delta.item_id == reasoning_item_id(delta.turn_id, delta.model_step)


class GenerationCounts(NamedTuple):
    """一次模型调用已经生成的字节数，各数都是本次尝试的累计值。

    Attributes:
        reasoning: 思考文字的字节数。
        text: 回复正文的字节数。
        arguments: 工具参数的字节数。
        tool: 正在生成参数的工具。
        attempt: 第几次尝试，从 1 开始。
        failure: 上一次尝试失败的类别，见 `FAILURE_KINDS`。
    """

    reasoning: int = 0
    text: int = 0
    arguments: int = 0
    tool: str | None = None
    attempt: int = 1
    failure: str | None = None

    def line(self) -> str:
        """写成一行进度，首次尝试省略后两项。

        Returns:
            以换行结尾的一行。
        """
        fields = [self.reasoning, self.text, self.arguments, self.tool or _NONE]
        if self.attempt > 1 or self.failure is not None:
            fields += [self.attempt, self.failure or _NONE]
        return " ".join(map(str, fields)) + "\n"


def latest_counts(text: str) -> GenerationCounts | None:
    """读取进度流最后一行。

    Args:
        text: 已收到的全部进度行。

    Returns:
        最新的进度；没有内容或格式不认识时为 None。
    """
    lines = text.splitlines()
    fields = lines[-1].split(" ") if lines else []
    numbers = [*fields[:3], *fields[4:5]]
    if len(fields) not in {4, 6} or not all(field.isdecimal() for field in numbers):
        return None
    failure = fields[5] if len(fields) == 6 else _NONE
    if failure not in {*FAILURE_KINDS, _NONE}:
        return None
    reasoning, text_length, arguments = (int(field) for field in fields[:3])
    return GenerationCounts(
        reasoning,
        text_length,
        arguments,
        tool=None if fields[3] == _NONE else fields[3],
        attempt=int(fields[4]) if len(fields) == 6 else 1,
        failure=None if failure == _NONE else failure,
    )
