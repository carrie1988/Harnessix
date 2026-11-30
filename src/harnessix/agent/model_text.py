"""Provider文本生命周期与公开投影；不承担模型尝试、工具调用或网络执行。"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from uuid import UUID

from harnessix.agent.generation_progress import GenerationProgress
from harnessix.agent.reasoning_preview import ReasoningPreview
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import AgentFailure, KernelError
from harnessix.domain.ids import new_id
from harnessix.domain.publication import (
    PublicOutputProtection,
    PublicTextStep,
    protect_request_json,
    protect_text,
)
from harnessix.domain.usage import ModelAttemptFinished, ModelAttemptStarted
from harnessix.models.contracts import (
    ModelRequest,
    ProviderEvent,
    ReasoningDelta,
    ResponseCompleted,
    TextCompleted,
    TextDelta,
    TextStarted,
)
from harnessix.thread.models import (
    EventPayload,
    ItemDelta,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    TextContent,
    Thread,
)

Commit = Callable[[UUID, UUID, Sequence[EventPayload]], Awaitable[Thread]]


@dataclass
class _TextItem:
    item_id: UUID
    text: str = ""
    released: int = 0
    completed: bool = False


@dataclass
class ModelTextPublication:
    """保持原终值一致性及安全增量序号；未发布尾部仅存在当前步骤内存中。"""

    request: ModelRequest
    token: CancelToken
    protection: PublicTextStep | None
    commit: Commit
    emit: Callable[[ItemDelta], None]
    items: dict[str, _TextItem] = field(default_factory=dict)
    characters: int = 0
    sequence: int = 0
    reasoning: ReasoningPreview | None = None
    progress: GenerationProgress | None = None
    # 作废过的尝试数：新尝试的正文换一个公开保护身份，已开始扫描的文本块不再写入（ADR 0144第5版）。
    discarded: int = 0

    def account(self, count: int) -> None:
        self.characters += count
        if self.characters > self.request.budget.max_output_chars:
            raise KernelError("model_output_too_large", "模型输出超过上限")

    async def accept(self, event: TextStarted | TextDelta | TextCompleted) -> None:
        if isinstance(event, TextStarted):
            await _start(self, event.content_id)
            return
        item = self.items.get(event.content_id)
        if item is None or item.completed:
            raise KernelError("invalid_provider_output", "文本块未开始或已结束")
        if isinstance(event, TextDelta):
            self.account(len(event.delta))
            item.text += event.delta
            self._progress().text(event.delta)
            prefix = await protect_text(
                self.protection, self.protection_id(event.content_id), event.delta, self.token
            )
            self.publish(item, prefix)
        else:
            await _complete(self, item, event)

    async def preview(self, event: ProviderEvent) -> bool:
        """思考增量交给本步骤的思考预览，并与工具参数的进度一起计入生成进度；返回True表示已消费。"""

        if self.reasoning is None:
            self.reasoning = ReasoningPreview(self.request, self.token, self.protection, self.emit)
        if isinstance(event, ReasoningDelta):
            self._progress().reasoning(event.delta)
        elif isinstance(event, ResponseCompleted):
            self._progress().close()
        # 进度事件也先经过思考预览：它不是思考增量，预览据此收尾（思考到此结束）。
        return await self.reasoning.observe(event) or self._progress().observe(event)

    async def watch(
        self, events: AsyncGenerator[ProviderEvent, None]
    ) -> AsyncGenerator[ProviderEvent, None]:
        """Provider事件原样传下去；尝试的开始与结束同时交给生成进度（第几次尝试、上次为什么失败）。"""

        async with aclosing(events) as source:
            async for event in source:
                if isinstance(event, ModelAttemptStarted | ModelAttemptFinished):
                    self._progress().attempt(event)
                yield event

    def protection_id(self, content_id: str) -> str:
        return content_id if not self.discarded else f"{content_id}#attempt{self.discarded}"

    def _progress(self) -> GenerationProgress:
        if self.progress is None:
            self.progress = GenerationProgress(self.request, self.emit)
        return self.progress

    def validate_prefix(self, item: _TextItem, prefix: str, *, final: bool = False) -> None:
        if not item.text.startswith(prefix, item.released) or (
            final and item.released + len(prefix) != len(item.text)
        ):
            raise KernelError("public_output_protection_failed", "公开文本保护改变原文")

    def publish(self, item: _TextItem, prefix: str) -> None:
        self.validate_prefix(item, prefix)
        item.released += len(prefix)
        if not prefix:
            return
        self.sequence += 1
        self.emit(
            ItemDelta(
                thread_id=self.request.thread_id,
                turn_id=self.request.turn_id,
                item_id=item.item_id,
                model_step=self.request.step,
                stream_sequence=self.sequence,
                delta=prefix,
            )
        )

    @property
    def all_completed(self) -> bool:
        return all(item.completed for item in self.items.values())

    @property
    def has_content(self) -> bool:
        return any(item.text for item in self.items.values())


async def _start(state: ModelTextPublication, content_id: str) -> None:
    if len(state.items) >= 128:
        raise KernelError("provider_item_limit", "模型步骤文本块数量超过上限")
    if content_id in state.items:
        raise KernelError("invalid_provider_output", "文本块 ID 重复")
    item = _TextItem(new_id())
    state.items[content_id] = item
    await state.commit(
        state.request.thread_id,
        state.request.turn_id,
        [ItemStarted(item_id=item.item_id, content=TextContent(kind="assistant_message"))],
    )


async def _complete(state: ModelTextPublication, item: _TextItem, event: TextCompleted) -> None:
    if item.text and item.text != event.text:
        raise KernelError("invalid_provider_output", "文本终值与增量不一致")
    prefix = ""
    protection_id = state.protection_id(event.content_id)
    if not item.text:
        state.account(len(event.text))
        item.text = event.text
        if state.protection is not None:
            prefix = await protect_text(state.protection, protection_id, event.text, state.token)
    tail = await protect_text(state.protection, protection_id, None, state.token)
    # 先校验完整终值和待提交事件，再发布最后尾部；无保护宿主保留仅终值无增量行为。
    state.validate_prefix(item, prefix + tail, final=state.protection is not None)
    await state.commit(
        state.request.thread_id,
        state.request.turn_id,
        [
            ItemFinished(
                item_id=item.item_id,
                status=ItemStatus.COMPLETED,
                content=TextContent(kind="assistant_message", text=event.text),
            )
        ],
    )
    state.publish(item, prefix + tail)
    item.completed = True


async def restart_attempt(state: ModelTextPublication, proposals: Sequence[object]) -> None:
    """同一步骤的新尝试从头生成；完整正文或工具调用交付之后拒绝（ADR 0144第3、5版）。

    思考预览与生成进度不建Item、不进模型历史，新尝试接着显示。断开前已经开始的正文只有空的开始事实与
    界面上的实时增量：标为失败后不进模型历史，界面撤下这段正文；新尝试的正文另起一个Item。
    """
    if proposals or any(item.completed for item in state.items.values()):
        raise KernelError("invalid_provider_output", "回复已完整交付后不得重试模型请求")
    if state.items:
        discarded = AgentFailure(
            code="provider_attempt_discarded",
            message="连接中断，这段回复作废，本步骤重新生成",
            retryable=True,
        )
        await state.commit(
            state.request.thread_id,
            state.request.turn_id,
            [
                ItemFinished(
                    item_id=item.item_id,
                    status=ItemStatus.FAILED,
                    content=TextContent(kind="assistant_message"),
                    error=discarded,
                )
                for item in state.items.values()
            ],
        )
        state.items.clear()
        state.characters = 0
        state.discarded += 1
    if state.reasoning is not None:
        await state.reasoning.restart()


async def protect_request(
    request: ModelRequest, protection: PublicOutputProtection | None, token: CancelToken
) -> None:
    """主模型与摘要模型共用出站检查；无保护宿主不新增序列化工作。"""
    if protection is not None:
        await protect_request_json(protection, request.model_dump(mode="json"), token)
