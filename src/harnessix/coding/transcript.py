"""把一轮对话写成公开协议事件。

事件是界面、SDK 与导出功能的唯一数据来源。每条记录的编号都由这一轮对话推导，任务中断后重新执行
时不会重复写入已经完成的记录。
"""

import hashlib
import json
from collections.abc import Mapping
from typing import Any, Literal, Self
from uuid import UUID, uuid5

from agentweft.adapters.langgraph import scope_of
from agentweft.adapters.redaction import Redactor
from agentweft.contracts import EventKind, Run

from harnessix.coding.contracts import Task
from harnessix.protocol.contracts import (
    ItemPublicEvent,
    PublicEventData,
    PublicFailure,
    PublicItem,
    PublicItemContent,
    PublicTextContent,
    PublicToolCallContent,
    PublicToolResultContent,
    PublicUsage,
    TurnStatePublicEvent,
    UsagePublicEvent,
)
from harnessix.protocol.wrap_up import WRAP_UP_TEXTS

# 事件中单段文字的字符上限，超过时只显示开头。一个事件必须能放进协议的一帧（1 MiB）。
_MAX_TEXT = 200_000

type ItemStatus = Literal["completed", "failed", "cancelled"]


class Transcript:
    """一轮对话的记录。

    Attributes:
        task: 任务。
        steps: 已经开始的模型调用次数。
        redact: 遮盖文字中的密钥。
        wrapping_up: 用户在本轮中要求收尾，不再做新的修改或检查。
        uncertain: 已经发出、不知道是否执行的调用。
    """

    def __init__(self, run: Run, task: Task, redact: Redactor) -> None:
        """创建空记录。

        Args:
            run: 当前运行。
            task: 任务。
            redact: 遮盖文字中的密钥。
        """
        self.task = task
        self.steps = 0
        self.redact = redact
        self.wrapping_up = False
        self.uncertain: set[UUID] = set()
        self._run = run
        self._finished: set[UUID] = set()
        self._open_calls: dict[UUID, None] = {}
        self._reported = [0, 0]
        self._status = ""

    @classmethod
    async def resumed(cls, run: Run, task: Task, redact: Redactor) -> Self:
        """接着之前写入的记录继续。任务首次执行时没有记录。

        Args:
            run: 当前运行。
            task: 任务。
            redact: 遮盖文字中的密钥。

        Returns:
            记录。
        """
        transcript = cls(run, task, redact)
        scope, after = scope_of(run), 0
        assert scope.run_id is not None
        while events := await scope.services.views.events(
            scope.principal.tenant_id, scope.run_id, after
        ):
            for event in events:
                if event.kind == EventKind.PROGRESS:
                    transcript._recall(event.payload["data"])
            after = events[-1].seq
        # 框架在进程意外退出时可能没有保存最近的用量，以记录为准。
        meter = scope.caller.meter
        meter.input_tokens = max(meter.input_tokens, transcript._reported[0])
        meter.output_tokens = max(meter.output_tokens, transcript._reported[1])
        return transcript

    def _recall(self, data: Any) -> None:
        """从一个已经写入的事件恢复进度。

        Args:
            data: 事件内容。
        """
        if data["type"] == "usage_updated":
            self.steps = max(self.steps, data["step"])
            self._reported[0] += data["usage"]["inputTokens"]
            self._reported[1] += data["usage"]["outputTokens"]
        elif data["type"] == "item_finished":
            self._remember(UUID(data["item"]["itemId"]), data["item"]["content"])

    def _remember(self, item_id: UUID, content: Mapping[str, Any]) -> None:
        """记住一条已经写入的记录。

        Args:
            item_id: 编号。
            content: 内容，键为协议中的名称。
        """
        self._finished.add(item_id)
        if content["kind"] == "tool_call":
            self._open_calls[UUID(content["callId"])] = None
        elif content["kind"] == "tool_result":
            self._open_calls.pop(UUID(content["callId"]), None)
        elif content["kind"] == "user_message" and content["text"] in WRAP_UP_TEXTS:
            self.wrapping_up = True

    @property
    def tokens(self) -> int:
        """已经用掉的令牌，输入与输出合计。"""
        return sum(self._reported)

    def identify(self, label: str) -> UUID:
        """推导本轮中一条记录的编号。

        Args:
            label: 记录在本轮中的唯一名称。

        Returns:
            编号，重新执行时相同。
        """
        return uuid5(self.task.turn_id, label)

    async def publish(self, data: PublicEventData) -> None:
        """写入一个事件，并立即通知客户端。

        Args:
            data: 事件。
        """
        content = _cleaned(data.model_dump(mode="json", by_alias=True), self.redact)
        await self._run.publish(EventKind.PROGRESS, {"data": content})
        # 事件默认攒 0.3 秒再写入；这里都是完整的步骤，用户正在等待，不再推迟。
        await scope_of(self._run).publisher.flush()  # type: ignore[attr-defined]

    async def state(self, status: str) -> None:
        """写入新的状态。

        Args:
            status: 状态；与当前状态相同时不写入。
        """
        if status != self._status:
            self._status = status
            await self.publish(TurnStatePublicEvent(status=status))

    async def item(
        self,
        item_id: UUID,
        content: PublicItemContent,
        *,
        status: ItemStatus = "completed",
        error: PublicFailure | None = None,
    ) -> None:
        """写入一条完成的记录。已经写入过的不再重复。

        Args:
            item_id: 编号。
            content: 内容。
            status: 结果。
            error: 失败原因。
        """
        if item_id in self._finished:
            return
        self._remember(item_id, content.model_dump(mode="json", by_alias=True))
        item = PublicItem(item_id=item_id, status=status, content=content, error=error)
        await self.publish(ItemPublicEvent(type="item_finished", item=item))

    async def said(
        self, item_id: UUID, text: str, *, origin: Literal["user", "harnessix"] = "user"
    ) -> None:
        """写入对模型说的一段话：用户开头的要求、中途追加的说明，或自动给出的提示。

        Args:
            item_id: 编号。
            text: 正文。
            origin: 是谁说的。
        """
        await self.item(item_id, PublicTextContent(kind="user_message", text=text, origin=origin))

    async def started(self, item_id: UUID, content: PublicItemContent) -> None:
        """写入一条正在进行的记录。

        Args:
            item_id: 编号。
            content: 目前的内容。
        """
        item = PublicItem(item_id=item_id, status="started", content=content)
        await self.publish(ItemPublicEvent(type="item_started", item=item))

    async def usage(self, step: int) -> None:
        """写入上次之后新增的用量，包括压缩上下文等内部调用的用量。

        Args:
            step: 刚刚结束的模型调用。
        """
        meter = scope_of(self._run).caller.meter
        spent = (meter.input_tokens, meter.output_tokens)
        added = [max(0, now - before) for now, before in zip(spent, self._reported, strict=True)]
        self._reported = [*spent]
        usage = PublicUsage(input_tokens=added[0], output_tokens=added[1], total_tokens=sum(added))
        await self.publish(UsagePublicEvent(step=step, usage=usage))

    async def abandon_calls(self) -> None:
        """为没有结果的工具调用写入“已取消”或“结果不明”，使每个调用都有结果。"""
        unsure = PublicFailure(code="unknown", message="取消时已经发出", category="tool")
        for call_id in [*self._open_calls]:
            sent = call_id in self.uncertain
            content = PublicToolResultContent(
                call_id=call_id,
                outcome="unknown" if sent else "cancelled",
                error=unsure if sent else None,
            )
            await self.result(content, status="cancelled")

    async def call(self, content: PublicToolCallContent) -> None:
        """写入一次工具调用。

        Args:
            content: 调用。
        """
        await self.item(self.identify(f"call:{content.call_id}"), content)

    async def result(
        self, content: PublicToolResultContent, *, status: ItemStatus = "completed"
    ) -> None:
        """写入一次工具调用的结果。

        Args:
            content: 结果。
            status: 记录的状态。
        """
        await self.item(self.identify(f"result:{content.call_id}"), content, status=status)


def _cleaned(value: Any, redact: Redactor) -> Any:
    """整理要写入的内容：隐藏密钥，截短过长的文字，替换数据库不能保存的字符。

    Args:
        value: JSON 值。
        redact: 遮盖文字中的密钥。

    Returns:
        整理后的值。
    """
    if isinstance(value, dict):
        return {_cleaned(name, redact): _cleaned(item, redact) for name, item in value.items()}
    if isinstance(value, list):
        return [_cleaned(item, redact) for item in value]
    if not isinstance(value, str):
        return value
    value = redact(value)
    if len(value) > _MAX_TEXT:
        value = f"{value[:_MAX_TEXT]}\n[内容过长，只显示前 {_MAX_TEXT} 个字符]"
    return value.replace("\x00", "\ufffd").encode("utf-8", "replace").decode()


def fingerprint(content: Mapping[str, Any]) -> str:
    """计算审批内容的摘要。

    Args:
        content: 要执行的内容。

    Returns:
        SHA-256 摘要。
    """
    text = json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
