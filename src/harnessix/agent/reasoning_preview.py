"""模型思考内容的实时预览：只作临时增量发布，不建Item、不进模型历史、不计入输出上限。

思考或整段生成工具参数时，流中可能几十秒没有正文（百炼qwen3.8实测13～27秒）。预览让界面实时看到
模型在想什么。每个模型步骤用确定的条目身份和独立序号，避免占用正文增量序号而让界面误判正文缺口；
发布前同样经过公开文本保护。单步累计最多发布64 KiB：一段增量加入后会超过上限时，这段增量整段不预览
（不截断），模型步骤本身不受影响。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID, uuid5

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.publication import PublicTextStep, protect_text
from harnessix.models.contracts import ModelRequest, ProviderEvent, ReasoningDelta
from harnessix.thread.models import ItemDelta

# 思考预览条目身份的命名空间与版本：`reasoning_item_id`以它和步骤号派生UUIDv5；客户端
# （`product_ui/projection.py`、`app_server/preview_streams.py`、`protocol/delta_streams.py`）
# 按同一算法识别思考增量。改动会让旧客户端把思考当成正文，因此带版本号。
REASONING_PREVIEW_VERSION = "harnessix.reasoning-preview/v1"
# 思考文本在公开文本保护步骤里的文本块标识；与正文的`content_id`分开，各自保留尾部。
# 同一步骤的第N次重新思考（N≥1）用`harnessix.reasoning.N`，因为已收尾的文本块不能再追加。
REASONING_CONTENT_ID = "harnessix.reasoning"
# 单个模型步骤（含同一步骤内的全部重试尝试）累计发布的思考预览上限，单位是UTF-8字节（64 KiB）；
# 它只限制界面预览的流量，与模型输出上限无关。
MAX_REASONING_PREVIEW_BYTES = 64 * 1024


def reasoning_item_id(turn_id: UUID, model_step: int) -> UUID:
    """派生某个Turn某个模型步骤的思考预览条目身份；客户端据此区分思考与正文。

    身份是确定的：同一`turn_id`与`model_step`总得到同一UUID，客户端无需事先登记即可识别。
    这个身份不对应任何持久Item。

    Args:
        turn_id: 思考所属Turn的身份，作为UUIDv5的命名空间。
        model_step: 模型步骤序号，从1开始，与`ModelRequest.step`一致。

    Returns:
        以`turn_id`为命名空间、以`"<REASONING_PREVIEW_VERSION>:<model_step>"`为名字的UUIDv5。
    """

    return uuid5(turn_id, f"{REASONING_PREVIEW_VERSION}:{model_step}")


@dataclass
class ReasoningPreview:
    """一个模型步骤的思考预览：独立序号、单步上限，思考结束时从公开保护中放出被扣住的尾部。

    创建与使用：`ModelTextPublication.preview`在本步骤第一次收到Provider事件时创建一个实例，
    此后本步骤（含同一步骤内断开重试的新尝试）的每个Provider事件先交给`observe`。
    生命周期：只存在于这一次模型步骤的采样调用中，不持久化；预览增量只经`emit`交给界面，
    不建Item、不进模型历史、不计入`max_output_chars`。
    并发：只在采样该步骤的那一个Task里使用，不加锁。
    """

    # 本步骤的模型请求；提供Thread、Turn身份与步骤号，用于构造`ItemDelta`。
    request: ModelRequest
    # 当前Turn的取消令牌；公开文本保护检查期间Turn被取消时抛出`TurnCancelled`。
    token: CancelToken
    # 本步骤的公开文本保护步骤（与正文共用）；None表示宿主未开启保护，增量原样预览。
    protection: PublicTextStep | None
    # 把预览增量交给宿主回调与订阅者的函数（`KernelServices.emit_delta`）；不持久化。
    emit: Callable[[ItemDelta], None]
    # 本步骤已接受预览的累计大小，单位是UTF-8字节（含重试时补的分隔空行）；跨尝试不清零。
    published_bytes: int = 0
    # 已发出的预览增量的流序号；从1开始逐条加1，与正文的增量序号互相独立。
    sequence: int = 0
    # 当前这一段思考是否已收尾；为True时后续思考增量仍被消费但不再预览，直到`restart`另起一段。
    ended: bool = False
    # 断开重试后新尝试的思考另起一段：用新的保护内容身份（已收尾的不能再写），前面空一行。
    # 本字段是当前是第几段，0是第一段。
    segment: int = 0
    # 下一段思考的第一条增量前要补的分隔文字（另起一段时是两个换行）；空串表示不补。
    separator: str = ""

    async def observe(self, event: ProviderEvent) -> bool:
        """消费一个Provider事件：思考增量在此预览并返回True，其他事件使这一段思考收尾并返回False。

        流程：
        1. 事件不是`ReasoningDelta`时，先收尾当前这一段思考（放出公开保护扣住的尾部），返回False，
           由调用方按原流程处理这个事件；
        2. 是思考增量时，把待补的分隔文字接在增量前面，按UTF-8字节计算大小；
        3. 这一段未收尾且累计大小加上本段不超过`MAX_REASONING_PREVIEW_BYTES`时，经公开文本保护
           取得可公开的前缀并发出；否则整段不预览（不截断）。无论是否预览，思考增量都已被消费。

        Args:
            event: Provider流中的下一个事件。

        Returns:
            True表示事件是思考增量且已在这里消费；False表示事件不是思考增量，调用方继续处理。

        Raises:
            TurnCancelled: 公开文本保护检查期间Turn被取消。
            KernelError: 公开文本保护检查未通过或没有做完（错误码见`protect_text`）。
        """

        if not isinstance(event, ReasoningDelta):
            await self._end()
            return False
        delta = self.separator + event.delta
        size = len(delta.encode("utf-8", "replace"))
        if not self.ended and self.published_bytes + size <= MAX_REASONING_PREVIEW_BYTES:
            self.published_bytes += size
            self.separator = ""
            self._emit(await protect_text(self.protection, self._content_id, delta, self.token))
        return True

    async def restart(self) -> None:
        """为同一步骤的新尝试另起一段思考：先放出上一段被扣住的尾部，新的思考空一行接着显示。

        上一段一个字节也没有预览过时，不另起一段，新尝试的思考直接沿用第一段的身份与状态。
        已累计的`published_bytes`不清零，单步上限对全部尝试合计生效。

        Raises:
            TurnCancelled: 收尾时的公开文本保护检查期间Turn被取消。
            KernelError: 收尾时的公开文本保护检查未通过或没有做完。
        """

        await self._end()
        if self.published_bytes:
            self.segment, self.ended, self.separator = self.segment + 1, False, "\n\n"

    async def _end(self) -> None:
        """收尾当前这一段思考：从公开文本保护取回扣住的尾部并发出，之后这一段不再预览。

        这一段已收尾或一个字节也没有预览过时什么也不做，因此重复调用是安全的。

        Raises:
            TurnCancelled: 公开文本保护检查期间Turn被取消。
            KernelError: 公开文本保护检查未通过或没有做完。
        """
        # 公开保护会扣住末尾可能构成密钥的字节，收尾才放出；之后本步骤的思考不再预览。
        if self.ended or not self.published_bytes:
            return
        self.ended = True
        self._emit(await protect_text(self.protection, self._content_id, None, self.token))

    @property
    def _content_id(self) -> str:
        """当前这一段思考在公开文本保护里的文本块标识。

        第一段是`REASONING_CONTENT_ID`，第N段（N≥1）是`REASONING_CONTENT_ID`加`.N`。
        """
        return (
            REASONING_CONTENT_ID if not self.segment else f"{REASONING_CONTENT_ID}.{self.segment}"
        )

    def _emit(self, prefix: str) -> None:
        """把一段已通过公开保护的思考文本作为下一条预览增量发出；空串不发出、不占序号。

        Args:
            prefix: 公开文本保护返回的可公开原文前缀，可能为空串。
        """
        if not prefix:
            return
        self.sequence += 1
        self.emit(
            ItemDelta(
                thread_id=self.request.thread_id,
                turn_id=self.request.turn_id,
                item_id=reasoning_item_id(self.request.turn_id, self.request.step),
                model_step=self.request.step,
                stream_sequence=self.sequence,
                delta=prefix,
            )
        )
