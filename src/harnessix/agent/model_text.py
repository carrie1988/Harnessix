"""Provider文本生命周期与公开投影；不承担模型尝试、工具调用或网络执行。

一个模型步骤里，Provider的每个正文块（`content_id`）对应一个助手消息Item：`TextStarted`时提交
`ItemStarted`，`TextCompleted`时提交带完整正文的`ItemFinished`。正文增量先经公开文本保护
（Secret扫描），只把保护确认可以公开的原文前缀作为临时增量（`ItemDelta`）发给界面；保护扣住的
尾部只存在于本步骤的内存中，正文块结束时才放出。思考增量与生成进度也在这里转交
`ReasoningPreview`与`GenerationProgress`。
"""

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

# 提交一批事实的函数，签名与`KernelServices.commit`相同：参数依次是Thread身份、Turn身份与按顺序
# 追加的事件载荷，先做公开输出检查再在Thread锁内以CAS追加，返回追加后的Thread投影。
Commit = Callable[[UUID, UUID, Sequence[EventPayload]], Awaitable[Thread]]


@dataclass
class _TextItem:
    """一个正文块在本步骤内存中的状态：对应的Item身份、已收到的正文与已公开的长度。

    由`_start`在收到`TextStarted`时创建，存放在`ModelTextPublication.items`里；只属于一次采样。
    """

    # 这个正文块对应的助手消息Item的身份；`ItemStarted`已经以它提交。
    item_id: UUID
    # 到目前为止收到的正文（增量拼接，或只有终值时的终值）。
    text: str = ""
    # `text`中已经作为增量发给界面的前缀长度，单位是Unicode字符数；其后的部分被公开保护扣住，
    # 或尚未到达。
    released: int = 0
    # 是否已收到`TextCompleted`并提交了`ItemFinished`；为True后不得再接收增量。
    completed: bool = False


@dataclass
class ModelTextPublication:
    """一个模型步骤的正文公开投影：提交正文Item，按公开保护发布增量，并累计输出字符数。

    保证：持久化的正文终值与增量拼接结果一致；发给界面的增量序号连续；公开保护扣住的尾部只存在
    于本步骤的内存中，不落盘也不发布，直到正文块结束且保护放出。
    创建与使用：`ModelSampler._consume_stream`为每次采样新建一个实例，交给`_StepStreamState`；
    `truncation_recovery`在响应终态时读取它的`items`与`request`。
    并发：只在采样该步骤的那一个Task里使用，不加锁。
    """

    # 本步骤的模型请求；提供Thread、Turn身份、步骤号与输出上限`budget.max_output_chars`。
    request: ModelRequest
    # 当前Turn的取消令牌；公开保护检查期间Turn被取消时抛出`TurnCancelled`。
    token: CancelToken
    # 本步骤的公开文本保护步骤；None表示宿主未开启保护，增量原样发布。
    protection: PublicTextStep | None
    # 提交事实的函数（见`Commit`）。
    commit: Commit
    # 把临时增量交给宿主回调与订阅者的函数（`KernelServices.emit_delta`）；不持久化。
    emit: Callable[[ItemDelta], None]
    # 本次尝试的正文块，按Provider的`content_id`索引；新尝试作废旧正文时清空。
    items: dict[str, _TextItem] = field(default_factory=dict)
    # 本次尝试已计入输出上限的累计量，单位是Unicode字符数：正文字符数，加上工具调用提案事件的
    # JSON字符数与被拒绝提案的原始参数字符数（见`_StepStreamState.add_proposal`）。
    characters: int = 0
    # 已发出的正文增量的流序号；从1开始逐条加1，跨正文块连续，跨尝试不清零。
    sequence: int = 0
    # 本步骤的思考预览；第一次调用`preview`时创建，None表示尚未创建。
    reasoning: ReasoningPreview | None = None
    # 本步骤的生成进度；第一次需要时由`_progress`创建，None表示尚未创建。
    progress: GenerationProgress | None = None
    # 作废过的尝试数：新尝试的正文换一个公开保护身份，已开始扫描的文本块不再写入（ADR 0144第5版）。
    discarded: int = 0

    def account(self, count: int) -> None:
        """把一段输出计入本次尝试的累计量，超过`max_output_chars`时让本步失败。

        Args:
            count: 新增的输出量，单位是Unicode字符数，不小于0。

        Raises:
            KernelError: `model_output_too_large`，累计量超过`request.budget.max_output_chars`。
        """
        self.characters += count
        if self.characters > self.request.budget.max_output_chars:
            raise KernelError("model_output_too_large", "模型输出超过上限")

    async def accept(self, event: TextStarted | TextDelta | TextCompleted) -> None:
        """处理一个正文块事件：开始时提交Item，增量时计量并发布可公开前缀，结束时提交终值。

        流程：
        1. `TextStarted`：交给`_start`，提交`ItemStarted`；
        2. 其余事件先按`content_id`找到正文块，找不到或已结束时抛出`invalid_provider_output`；
        3. `TextDelta`：计入输出上限，追加正文，计入生成进度，经公开保护后发布可公开前缀；
        4. `TextCompleted`：交给`_complete`，核对终值并提交`ItemFinished`。

        Args:
            event: `ResponseStarted`之后收到的正文块事件。

        Raises:
            KernelError: `invalid_provider_output`，正文块未开始、已结束、`content_id`重复或终值与
                增量不一致；`provider_item_limit`，本步正文块超过128个；`model_output_too_large`，
                输出超过上限；`public_output_protection_failed`等公开保护错误（见`protect_text`）；
                以及提交失败（见`KernelServices.commit`）。
            TurnCancelled: 公开保护检查或提交期间Turn被取消。
        """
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
        """思考增量交给本步骤的思考预览，并与工具参数的进度一起计入生成进度；返回True表示已消费。

        `ResponseStarted`之后的每个事件都先经过这里：思考增量计入生成进度并预览；响应终态取消
        生成进度挂起的补发；任何非思考事件使当前这一段思考收尾；工具参数进度事件由生成进度消费。

        Args:
            event: Provider流中的下一个事件。

        Returns:
            True表示事件是思考增量或工具参数进度，已在这里消费；False表示调用方继续处理该事件。

        Raises:
            TurnCancelled: 思考预览的公开保护检查期间Turn被取消。
            KernelError: 思考预览的公开保护检查未通过或没有做完。
        """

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
        """包装Provider事件流：事件原样传下去，尝试的开始与结束同时交给生成进度。

        生成进度据此显示第几次尝试与上次失败的类别。本生成器被关闭（正常结束、异常或取消）时，
        `aclosing`同时关闭`events`，Provider随之断开连接。

        Args:
            events: Provider的事件流（`ModelProvider.stream`的返回值）。

        Yields:
            `events`中的每个事件，顺序与内容不变。
        """

        async with aclosing(events) as source:
            async for event in source:
                if isinstance(event, ModelAttemptStarted | ModelAttemptFinished):
                    self._progress().attempt(event)
                yield event

    def protection_id(self, content_id: str) -> str:
        """给出正文块在公开文本保护里使用的标识。

        还没有作废过尝试时就是`content_id`；作废过N次后是`content_id#attemptN`，因为新尝试可能
        复用同一个`content_id`，而保护里已开始扫描的文本块不能再写入（ADR 0144第5版）。

        Args:
            content_id: Provider给出的正文块标识。

        Returns:
            公开文本保护里使用的文本块标识。
        """
        return content_id if not self.discarded else f"{content_id}#attempt{self.discarded}"

    def _progress(self) -> GenerationProgress:
        """返回本步骤的生成进度，第一次调用时创建。

        Returns:
            本步骤唯一的`GenerationProgress`实例。
        """
        if self.progress is None:
            self.progress = GenerationProgress(self.request, self.emit)
        return self.progress

    def validate_prefix(self, item: _TextItem, prefix: str, *, final: bool = False) -> None:
        """核对公开保护返回的文本确实是正文中尚未公开部分的原文前缀，防止保护改写正文。

        Args:
            item: 要发布增量的正文块。
            prefix: 公开保护返回的、准备发布的文本。
            final: 为True时还要求`prefix`恰好是全部尚未公开的部分（正文块结束时不得遗留尾部）。

        Raises:
            KernelError: `public_output_protection_failed`，`prefix`不是从`item.released`开始的原文
                前缀，或`final`为True时没有覆盖到正文末尾。
        """
        if not item.text.startswith(prefix, item.released) or (
            final and item.released + len(prefix) != len(item.text)
        ):
            raise KernelError("public_output_protection_failed", "公开文本保护改变原文")

    def publish(self, item: _TextItem, prefix: str) -> None:
        """核对并发布一段可公开的正文前缀：前移已公开长度，非空时作为下一条增量发出。

        Args:
            item: 要发布增量的正文块。
            prefix: 公开保护返回的可公开原文前缀；空串只做核对，不发出、不占序号。

        Raises:
            KernelError: `public_output_protection_failed`，见`validate_prefix`。
        """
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
        """本次尝试的全部正文块是否都已结束；没有正文块时为True。"""
        return all(item.completed for item in self.items.values())

    @property
    def has_content(self) -> bool:
        """本次尝试是否至少有一个正文块收到了非空正文。"""
        return any(item.text for item in self.items.values())


async def _start(state: ModelTextPublication, content_id: str) -> None:
    """登记一个新的正文块并立即提交它的`ItemStarted`（空的助手消息）。

    Args:
        state: 本步骤的正文公开投影。
        content_id: Provider给出的正文块标识，在本次尝试内唯一。

    Raises:
        KernelError: `provider_item_limit`，本次尝试已有128个正文块；`invalid_provider_output`，
            `content_id`重复；以及提交失败（见`KernelServices.commit`）。
        TurnCancelled: 提交前的公开检查期间Turn被取消。
    """
    # 每次尝试最多128个正文块；已有128个时再开始新的正文块即失败。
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
    """结束一个正文块：核对终值，提交带完整正文的`ItemFinished`，再发布保护放出的最后一段。

    流程：
    1. 收到过增量时，终值必须与增量拼接结果相同，否则抛出`invalid_provider_output`；
    2. 只有终值、没有增量时，把终值计入输出上限并记为正文；开启了保护时把终值整段交给保护，
       得到可公开前缀；
    3. 结束该正文块的保护，取回被扣住的尾部；
    4. 先核对“前缀+尾部”恰好是全部未公开的原文（开启保护时），再提交`ItemFinished`；
    5. 提交成功后才发布“前缀+尾部”并标记正文块已结束。任一步失败时不发布尾部，正文块保持未结束。

    Args:
        state: 本步骤的正文公开投影。
        item: 要结束的正文块，调用方保证它尚未结束。
        event: Provider给出的正文终值事件。

    Raises:
        KernelError: `invalid_provider_output`，终值与增量不一致；`model_output_too_large`，
            只有终值时超过输出上限；`public_output_protection_failed`等公开保护错误；以及提交失败。
        TurnCancelled: 公开保护检查或提交期间Turn被取消。
    """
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

    流程：
    1. 上一尝试已有工具调用提案或已结束的正文块时，抛出`invalid_provider_output`，不写任何事实；
    2. 有未结束的正文块时，把它们一次性提交为失败（错误码`provider_attempt_discarded`），清空
       正文块与输出字符计数，作废次数加1（新尝试换用新的公开保护标识）；
    3. 思考预览已创建时，让它另起一段。

    Args:
        state: 本步骤的正文公开投影。
        proposals: 上一尝试已收到的工具调用提案；非空即拒绝重试。

    Raises:
        KernelError: `invalid_provider_output`，回复已完整交付；以及提交失败
            （见`KernelServices.commit`）。
        TurnCancelled: 提交前的公开检查期间Turn被取消。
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
    """在发出模型请求之前检查整个请求可以公开；主模型与摘要模型共用。

    `protection`为None时直接返回，不把请求序列化成JSON。

    Args:
        request: 将要发给Provider的完整请求。
        protection: 宿主的公开输出保护；None表示未开启。
        token: 当前Turn的取消令牌。

    Raises:
        KernelError: 请求含受保护内容，或检查没有做完（错误码见`protect_request_json`）。
        TurnCancelled: 检查期间Turn被取消。
    """
    if protection is not None:
        await protect_request_json(protection, request.model_dump(mode="json"), token)
