"""模型请求进行中的生成进度：只作临时增量发布，不建Item、不进模型历史、不计入输出上限。

模型思考很久，或整段生成写文件的参数时，界面此前几分钟没有任何变化（思考预览到64 KiB为止，
工具参数完全没有增量），Token与费用也要等请求结束才更新，用户无从判断是不是卡住了。
这里按类别累计本步骤已生成的UTF-8字节数——思考、正文、工具参数——每秒至多发布一次，只有数字和
工具名，没有内容。每个模型步骤用确定的条目身份和独立序号，客户端据此与正文、思考预览区分。
同一步骤的请求失败后自动重试时，这一行还带上第几次尝试与上次失败的类别（只有固定的几个词），
界面据此说明为什么还在等（Beta Issue #11）。

压缩较早的对话时，摘要请求开始前用另一个条目身份发布一行（ADR 0167）：此时Turn处于准备上下文，
界面据此写“正在压缩较早的对话”，而不是笼统的“准备中”。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from typing import Final, NamedTuple
from uuid import UUID, uuid5

from harnessix.domain.usage import ModelAttemptFinished, ModelAttemptStarted
from harnessix.models.contracts import ModelRequest, ProviderEvent, ToolArgumentsProgress
from harnessix.thread.models import ItemDelta

# 主请求生成进度条目身份的命名空间与版本：`generation_progress_item_id`以它和步骤号派生UUIDv5；
# 客户端（`product_ui/projection.py`、`app_server/preview_streams.py`）按同一算法识别进度增量。
GENERATION_PROGRESS_VERSION: Final = "harnessix.generation-progress/v1"
# 压缩摘要请求进度条目身份的命名空间与版本（ADR 0167）；与主请求的进度流区分。
COMPACTION_PROGRESS_VERSION: Final = "harnessix.compaction-progress/v1"
# 两次发布进度行的最短间隔，单位是秒；模块说明里“每秒至多发布一次”即此值。
PROGRESS_INTERVAL_SECONDS: Final = 1.0
# 进度行里“没有值”的占位：工具名未知、或没有上次失败类别时写这个字符，保证字段数固定。
_UNKNOWN_TOOL: Final = "-"
# 失败尝试的错误码到公开的类别；只发布类别，不发布原始错误。
# 三个错误码与`provider_stop.SERVICE_FAILURE_CODES`相同：连接或超时、限流、服务端内部错误；
# 其余错误码归为`other`。
_FAILURE_KINDS: Final = {
    "provider_transport": "network",
    "provider_rate_limit": "rate_limit",
    "provider_provider_internal": "server",
}
# 进度行里允许出现的全部失败类别；`latest_counts`据此拒绝不认识的取值。
FAILURE_KINDS: Final = frozenset({*_FAILURE_KINDS.values(), "other"})


def generation_progress_item_id(turn_id: UUID, model_step: int) -> UUID:
    """派生某个Turn某个模型步骤主请求的生成进度条目身份；客户端据此区分进度与正文、思考预览。

    Args:
        turn_id: 进度所属Turn的身份，作为UUIDv5的命名空间。
        model_step: 模型步骤序号，从1开始，与`ModelRequest.step`一致。

    Returns:
        以`turn_id`为命名空间、以`"<GENERATION_PROGRESS_VERSION>:<model_step>"`为名字的UUIDv5；
        同样的输入总得到同样的值，不对应任何持久Item。
    """

    return uuid5(turn_id, f"{GENERATION_PROGRESS_VERSION}:{model_step}")


def compaction_progress_item_id(turn_id: UUID, model_step: int) -> UUID:
    """派生某个模型步骤之前压缩摘要请求的进度条目身份；与该步主请求的进度流区分。

    Args:
        turn_id: 进度所属Turn的身份，作为UUIDv5的命名空间。
        model_step: 压缩之后将要执行的模型步骤序号（摘要请求的`ModelRequest.step`）。

    Returns:
        以`turn_id`为命名空间、以`"<COMPACTION_PROGRESS_VERSION>:<model_step>"`为名字的UUIDv5。
    """

    return uuid5(turn_id, f"{COMPACTION_PROGRESS_VERSION}:{model_step}")


class GenerationCounts(NamedTuple):
    """一个模型步骤到目前为止生成的UTF-8字节数，按类别累计；tool是最近在生成参数的工具。

    内核的`GenerationProgress`持有并更新它，`line`把它写成进度流的一行；界面侧
    （`product_ui/generation_estimate.py`）用`latest_counts`从进度流读回。不可变，更新时用
    `_replace`得到新值。
    """

    # 当前尝试已生成的思考文本大小，单位是UTF-8字节。
    reasoning: int = 0
    # 当前尝试已生成的正文大小，单位是UTF-8字节。
    text: int = 0
    # 最近一个工具调用已生成的参数大小，单位是UTF-8字节；取Provider进度事件报告的累计值。
    arguments: int = 0
    # 最近在生成参数的工具名；None表示还没有工具调用或Provider没有报告工具名。
    tool: str | None = None
    # 本步骤第几次尝试，从1开始，最大32（与`ModelAttemptStarted.index`一致）。
    attempt: int = 1
    # 上一次失败尝试的类别（`FAILURE_KINDS`之一）；None表示本步骤还没有失败尝试。
    failure: str | None = None

    def line(self) -> str:
        """把计数写成进度流的一行；每行都是累计值，客户端只需要最近一行。

        格式是用空格分隔的字段、末尾一个换行：`思考字节 正文字节 参数字节 工具名`；
        `attempt`大于1或已有失败类别时再追加`尝试序号 失败类别`两项。没有值的工具名与失败类别
        写`_UNKNOWN_TOOL`（`-`）。

        Returns:
            以一个换行符结尾的一行文本，含4个或6个字段。
        """

        line = f"{self.reasoning} {self.text} {self.arguments} {self.tool or _UNKNOWN_TOOL}"
        if self.attempt > 1 or self.failure is not None:
            line += f" {self.attempt} {self.failure or _UNKNOWN_TOOL}"
        return line + "\n"


def latest_counts(text: str) -> GenerationCounts | None:
    """解析进度流的最后一行，得到当前计数；格式与`GenerationCounts.line`相同。

    Args:
        text: 一个进度条目到目前为止收到的全部增量拼接成的文本。

    Returns:
        最后一行的计数；工具名与失败类别是`-`时对应字段为None。以下情况返回None：`text`为空；
        字段数不是4或6；前三个字段不全是十进制数字；第5个字段不是十进制数字；第6个字段不是
        `FAILURE_KINDS`之一或`-`。
    """

    lines = text.splitlines()
    fields = lines[-1].split(" ") if lines else []
    if len(fields) not in {4, 6} or not all(field.isdecimal() for field in fields[:3]):
        return None
    reasoning, body, arguments = (int(field) for field in fields[:3])
    counts = GenerationCounts(
        reasoning, body, arguments, None if fields[3] == _UNKNOWN_TOOL else fields[3]
    )
    if len(fields) == 4:
        return counts
    attempt, failure = fields[4], fields[5]
    if not attempt.isdecimal() or failure not in {*FAILURE_KINDS, _UNKNOWN_TOOL}:
        return None
    return counts._replace(
        attempt=int(attempt), failure=None if failure == _UNKNOWN_TOOL else failure
    )


def utf8_size(text: str) -> int:
    """计算文本按UTF-8编码后的字节数；无法编码的孤立代理字符按替换字符`?`计1字节。

    Args:
        text: 一段生成的增量文本。

    Returns:
        UTF-8字节数，不小于0。
    """
    return len(text.encode("utf-8", "replace"))


@dataclass
class GenerationProgress:
    """一个模型步骤的生成进度：累计各类输出的字节数，有变化时每秒至多发布一次。

    创建与使用：`ModelTextPublication._progress`在本步骤第一次需要时创建，此后本步骤的思考增量、
    正文增量、工具参数进度事件与尝试开始/结束事件都交给它。生命周期：只存在于这一次模型步骤的
    采样调用中；进度只经`emit`作为临时增量发布，不建Item、不进模型历史、不计入输出上限。
    并发：只在采样该步骤的Task与同一事件循环的定时回调里使用，不加锁；节流补发依赖正在运行的
    事件循环（`asyncio.get_running_loop`）。
    """

    # 本步骤的模型请求；提供Thread、Turn身份与步骤号，用于构造`ItemDelta`。
    request: ModelRequest
    # 把进度增量交给宿主回调与订阅者的函数（`KernelServices.emit_delta`）；不持久化。
    emit: Callable[[ItemDelta], None]
    # 单调时钟，返回秒；测试可替换。
    clock: Callable[[], float] = monotonic
    # 两次发布之间的最短间隔，单位是秒；默认`PROGRESS_INTERVAL_SECONDS`。
    interval_seconds: float = PROGRESS_INTERVAL_SECONDS
    # 到目前为止的累计计数（可能还没有发布）。
    counts: GenerationCounts = GenerationCounts()
    # 已发出的进度增量的流序号；从1开始逐条加1，与正文、思考预览的序号互相独立。
    sequence: int = 0
    # 最近一次发布的计数；None表示还没有发布过。与`counts`相同时不重复发布。
    _published: GenerationCounts | None = None
    # 最近一次发布时`clock`的读数，单位是秒；None表示还没有发布过（下一次变化立即发布）。
    _published_at: float | None = None
    # 节流期内挂起的补发定时器；None表示没有挂起的补发。
    _deferred: asyncio.TimerHandle | None = None

    def reasoning(self, delta: str) -> None:
        """把一段思考增量的UTF-8字节数计入思考计数，并按节流规则发布。

        Args:
            delta: Provider给出的思考增量文本。
        """
        self._advance(self.counts._replace(reasoning=self.counts.reasoning + utf8_size(delta)))

    def text(self, delta: str) -> None:
        """把一段正文增量的UTF-8字节数计入正文计数，并按节流规则发布。

        Args:
            delta: Provider给出的正文增量文本。
        """
        self._advance(self.counts._replace(text=self.counts.text + utf8_size(delta)))

    def observe(self, event: ProviderEvent) -> bool:
        """消费工具参数的进度事件：用事件里的累计字节数与工具名替换当前值，并按节流规则发布。

        Args:
            event: Provider流中的下一个事件。

        Returns:
            事件是`ToolArgumentsProgress`时为True（已在这里消费）；其他事件为False，
            由调用方继续处理。
        """

        if not isinstance(event, ToolArgumentsProgress):
            return False
        self._advance(self.counts._replace(arguments=event.utf8_bytes, tool=event.tool))
        return True

    def attempt(self, event: ModelAttemptStarted | ModelAttemptFinished) -> None:
        """记下失败尝试的类别；重试开始时发布第几次尝试，让界面说明为什么还在等。

        尝试结束且带错误时，只把错误码映射成`FAILURE_KINDS`之一记下，不发布；尝试序号大于1的
        尝试开始时，计数清零（保留失败类别）并立即发布，不受节流间隔限制。第一次尝试开始时
        什么也不做。

        Args:
            event: 本步骤一次尝试的开始或结束事件。
        """

        if isinstance(event, ModelAttemptFinished):
            if event.error is not None:
                kind = _FAILURE_KINDS.get(event.error.code, "other")
                self.counts = self.counts._replace(failure=kind)
        elif event.index > 1:
            # 新尝试从头生成：上一次断开前的思考与参数不再计入估算。重试要马上让用户知道，不节流。
            self.counts = GenerationCounts(attempt=event.index, failure=self.counts.failure)
            self._publish()

    def close(self) -> None:
        """取消挂起的节流补发；在步骤的响应已经结束时调用，之后不再补发。

        没有挂起的补发时什么也不做，可重复调用。
        """

        if self._deferred is not None:
            self._deferred.cancel()
            self._deferred = None

    def _advance(self, counts: GenerationCounts) -> None:
        """记下新的计数，按节流规则发布：距上次发布满一个间隔则立即发布，否则到期补发一次。

        节流期内已经挂起补发时不再挂第二个，到期时发布那时最新的计数。

        Args:
            counts: 更新后的累计计数。
        """
        self.counts = counts
        # 距可以再次发布还要等的秒数；从未发布过时为0（立即发布），不大于0时也立即发布。
        wait_seconds = (
            0.0
            if self._published_at is None
            else (self._published_at + self.interval_seconds - self.clock())
        )
        if wait_seconds <= 0:
            self._publish()
        elif self._deferred is None:
            # 节流期内的变化到期补发：之后可能很久没有新事件。实测百炼在补丁内容（嵌套在数组里的
            # 参数）生成完之前不返回任何片段，开头的十个字节如果不补发，界面要等到整段结束才知道
            # 模型在生成修改。
            self._deferred = asyncio.get_running_loop().call_later(wait_seconds, self._publish)

    def _publish(self) -> None:
        """立即发布当前计数，并取消挂起的补发；计数与上次发布的相同时不发布、不占序号。"""
        self.close()
        counts = self.counts
        if counts == self._published:
            return
        self._published, self._published_at = counts, self.clock()
        self.sequence += 1
        self.emit(
            ItemDelta(
                thread_id=self.request.thread_id,
                turn_id=self.request.turn_id,
                item_id=generation_progress_item_id(self.request.turn_id, self.request.step),
                model_step=self.request.step,
                stream_sequence=self.sequence,
                delta=counts.line(),
            )
        )


def announce_compaction(request: ModelRequest, emit: Callable[[ItemDelta], None]) -> None:
    """在压缩摘要请求开始时发布一行压缩进度（ADR 0167），界面据此说明正在压缩较早的对话。

    这一行是全零计数，流序号固定为1，条目身份是`compaction_progress_item_id`；之后摘要请求不再
    发布进度。

    Args:
        request: 压缩摘要请求；提供Thread、Turn身份与步骤号。
        emit: 把增量交给宿主回调与订阅者的函数；不持久化。
    """

    emit(
        ItemDelta(
            thread_id=request.thread_id,
            turn_id=request.turn_id,
            item_id=compaction_progress_item_id(request.turn_id, request.step),
            model_step=request.step,
            stream_sequence=1,
            delta=GenerationCounts().line(),
        )
    )
