"""收尾：用户要求收尾之后不再发起新的修改或检查，模型只能给出总结（Beta Issue #4）。

一键收尾（Ctrl+F）与运行时间检查点的“收尾”都替用户发一段固定说明。0.10.0b24：说明已经进入会话，
模型仍又读了README、跑了两条命令检查，53秒后才结束——说明只在下一步被模型看到，模型也可以不照做。
现在由宿主保证：说明一旦记入本轮，尚未开始的命令、修改等经审批边界的调用不再执行（如实告诉模型），
之后的模型步骤不提供任何工具；同一步里已提出的只读读取照常完成（毫秒级，不经审批边界）。
判定只看本轮已持久化的用户消息，恢复重放得到相同结论。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from harnessix.agent.ports import ModelToolCallAdmission, ModelToolSelection, ModelToolView
from harnessix.domain.errors import AgentFailure
from harnessix.domain.models import ToolDescriptor
from harnessix.thread.models import TextContent, ToolCallContent, Turn

# 运行中的一轮按Ctrl+F，或检查点询问时选“收尾”。
WRAP_UP_STEER: Final = (
    "请现在收尾：不要再做新的修改或检查，直接给出最终总结——已经完成了什么、"
    "哪些没有来得及做、哪些你没能验证需要我自己确认。"
)
# 检查点暂停之后选“收尾”：开新的一轮。
WRAP_UP_PROMPT: Final = (
    "上一轮已暂停。请不要再做新的修改或检查，直接给出最终总结："
    "已经完成了什么、哪些没有来得及做、哪些你没能验证需要我自己确认。"
)
# 判定“本轮已要求收尾”时逐字比对的两段固定说明；改动文字会让已持久化的旧说明不再被识别。
WRAP_UP_TEXTS: Final = frozenset({WRAP_UP_STEER, WRAP_UP_PROMPT})
# 收尾之后每一步的工具目录说明（随目录说明放在请求末尾）。0.10.0b36：百炼qwen3.8-flash
# 在不带工具的请求里仍连续4～6次发出工具调用，每次只得到“工具未注册”，半分钟后才给出总结。
WRAP_UP_NOTICE: Final = (
    "用户已要求收尾：这一步不提供任何工具，任何工具调用都不会执行。"
    "请直接用文字给出最终总结：已经完成了什么、哪些没有来得及做、哪些没能验证需要用户自己确认。"
)
# 收尾之后仍被提出的调用得到的失败结果：如实告诉模型调用没有执行。
WRAP_UP_REFUSAL: Final = AgentFailure(
    code="tool_wrap_up_requested",
    message="你已要求收尾，这次调用没有执行；请直接给出最终总结",
)


def wrap_up_requested(turn: Turn) -> bool:
    """判断本轮是否已记入收尾说明（用户消息与运行中补充的说明都算）。

    Args:
        turn: 当前Turn，只读它已持久化的Item。

    Returns:
        某个用户消息Item的正文与`WRAP_UP_TEXTS`中的一段逐字相同时为真。
    """

    return any(
        isinstance(item.content, TextContent)
        and item.content.kind == "user_message"
        and item.content.text in WRAP_UP_TEXTS
        for item in turn.items
    )


@dataclass(frozen=True, slots=True)
class WrapUpToolView:
    """收尾之后不提供工具、不准入尚未开始的调用；之前照原视图，没有原视图时提供全部工具。

    Attributes:
        inner: 被包装的原工具视图；None表示没有原视图，收尾之前提供全部工具。
    """

    inner: ModelToolView | None = None

    @property
    def reads_turn_in_place(self) -> bool:
        """没有内层视图时select只读本轮用户消息的正文，Runtime不必先深拷贝Turn（ADR 0168）。"""
        return self.inner is None

    def select(
        self, turn: Turn, definitions: tuple[ToolDescriptor, ...]
    ) -> ModelToolSelection | tuple[ToolDescriptor, ...]:
        """实现`ModelToolView.select`：已要求收尾时不给任何工具并附收尾说明，否则交给内层视图。

        Args:
            turn: 当前Turn。
            definitions: 本步可用的全部工具描述。

        Returns:
            已要求收尾时为不含工具、带`WRAP_UP_NOTICE`的选择；没有内层视图时为包含全部
            `definitions`的选择；否则为内层视图的结果。
        """
        if wrap_up_requested(turn):
            return ModelToolSelection((), notice=WRAP_UP_NOTICE)
        if self.inner is None:
            return ModelToolSelection(definitions)
        return self.inner.select(turn, definitions)

    def admit_call(self, turn: Turn, call: ToolCallContent) -> AgentFailure | None:
        """实现`ModelToolCallAdmission.admit_call`：已要求收尾时拒绝调用，否则沿用内层视图的判定。

        内层视图不做准入判定（或没有内层视图）时一律放行。

        Args:
            turn: 当前Turn。
            call: 模型提出的工具调用。

        Returns:
            拒绝时为失败原因（收尾时是`WRAP_UP_REFUSAL`）；放行时为None。
        """
        if wrap_up_requested(turn):
            return WRAP_UP_REFUSAL
        if isinstance(self.inner, ModelToolCallAdmission):
            return self.inner.admit_call(turn, call)
        return None
