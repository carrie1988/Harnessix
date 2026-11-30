"""进程内的Thread投影解析缓存（ADR 0133）：原字节没有变化时不重复解析同一份投影。

职责：按Thread记住最近一份“原字节SHA-256与投影版本→已解析并通过内容校验的Thread”；追加提交成功后，
用写入方刚归约出的Thread预填这一份，提交后的第一次读取不再解析（ADR 0168 D1）。
非职责：不读数据库、不验证签名或摘要、不判断投影是否可信、不落盘。每次读取仍由调用方取回原行、
重算摘要并完成全部存储侧校验；只有调用方本次算出的摘要与版本都与记录相同时才复用解析结果。
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.session.projection_identity import identical
from harnessix.session.store_publication import require_projection_content_version
from harnessix.thread.models import Thread
from harnessix.thread.tool_rejections import require_closed_rejections

# 最多为这么多个Thread保留解析结果（待确认的写入也用同一上限）；超出时淘汰最久未用的。
MAX_CACHED_THREADS = 16
# 每个缓存的第1次及此后每第N次预填，先真正解析提交的原字节，再与写入方的Thread逐层比较
# （ADR 0168 D1）。
PREFILL_CHECK_EVERY = 16
# 本模块的日志记录器；只在预填核对发现不一致时记一条警告（含Thread身份与序号，不含投影内容）。
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _ParsedProjection:
    """一份解析结果，连同它所来自的原字节摘要与投影版本；只在`ParsedProjectionCache`内部使用，
    不可变。

    Attributes:
        snapshot_sha256: 被解析原字节的SHA-256，64位小写十六进制。
        projection_version: 解析时按的投影内容版本，1到22。
        thread: 解析并通过版本内容与拒绝闭合校验的Thread。
    """

    snapshot_sha256: str
    projection_version: int
    thread: Thread


@dataclass(frozen=True, slots=True)
class WrittenProjection:
    """写入事务写下的投影原文及其SHA-256与投影版本；摘要就是行内摘要与签名检查点所记的那个。

    由`sqlite_publication.save_projection`创建，经`ParsedProjectionCache.stage_written`暂存，
    提交成功后用于预填；不可变。

    Attributes:
        encoded: 写入`agent_threads.snapshot_json`的投影原文。
        snapshot_sha256: `encoded`的UTF-8字节的SHA-256。
        projection_version: 写入的投影版本，当前总是22。
    """

    encoded: str
    snapshot_sha256: str
    projection_version: int


class ParsedProjectionCache:
    """单个Store实例内的投影解析结果；每个Thread只留最近一份，超过上限淘汰最久未用的Thread。

    由`SQLiteSessionStore`创建并独占，读取投影时经`parse_projection`查询与记录，
    追加提交时经`stage_written`与`confirm_written`预填。只在一个事件循环里使用，不加锁。
    命中时多个读取方拿到同一个Thread对象：Thread及其内部模型都是冻结模型，
    读取方不得原地修改其中的JSON容器。

    Attributes:
        prefills: 已经尝试预填的次数（诊断用）。
        prefill_checks: 其中做了往返核对的次数。
        prefill_mismatches: 核对出不一致的次数；非零后本缓存不再预填。
    """

    def __init__(
        self, max_threads: int = MAX_CACHED_THREADS, *, check_every: int | None = None
    ) -> None:
        """创建一个空缓存。

        Args:
            max_threads: 最多为多少个Thread保留解析结果；待确认的写入也用同一上限。
                默认`MAX_CACHED_THREADS`。
            check_every: 每隔多少次预填做一次往返核对；`None`时取`PREFILL_CHECK_EVERY`。
                第1次预填总是核对。
        """
        self._max_threads = max_threads
        self._entries: OrderedDict[UUID, _ParsedProjection] = OrderedDict()
        self._written: OrderedDict[UUID, tuple[Thread, WrittenProjection]] = OrderedDict()
        self._check_every = PREFILL_CHECK_EVERY if check_every is None else check_every
        # 诊断计数：预填次数、其中做了往返核对的次数、核对出不一致的次数（非零后不再预填）。
        self.prefills = 0
        self.prefill_checks = 0
        self.prefill_mismatches = 0

    def parsed(
        self, thread_id: UUID, snapshot_sha256: str, projection_version: int
    ) -> Thread | None:
        """查找一份解析结果；摘要与版本都与该Thread最近一份记录相同才命中，
        命中时把该Thread标为最近使用。

        Args:
            thread_id: 投影所属的Thread。
            snapshot_sha256: 调用方本次对投影原字节算出的SHA-256。
            projection_version: 投影行或检查点声明的投影版本。

        Returns:
            命中时返回记录里的Thread（多个读取方共用同一对象）；没有记录或摘要、
            版本不同时返回`None`。
        """
        entry = self._entries.get(thread_id)
        if (
            entry is None
            or entry.snapshot_sha256 != snapshot_sha256
            or entry.projection_version != projection_version
        ):
            return None
        self._entries.move_to_end(thread_id)
        return entry.thread

    def record(
        self, thread_id: UUID, snapshot_sha256: str, projection_version: int, thread: Thread
    ) -> None:
        """记录刚由这份原字节解析并通过内容校验的Thread，替换该Thread的旧记录；
        超过上限时淘汰最久未用的Thread。

        Args:
            thread_id: 投影所属的Thread。
            snapshot_sha256: 原字节的SHA-256。
            projection_version: 解析时按的投影版本。
            thread: 解析并校验通过的Thread。
        """
        self._entries[thread_id] = _ParsedProjection(snapshot_sha256, projection_version, thread)
        self._entries.move_to_end(thread_id)
        while len(self._entries) > self._max_threads:
            self._entries.popitem(last=False)

    def stage_written(self, thread: Thread, written: WrittenProjection) -> None:
        """在写入事务内记下刚写入的投影；提交成功之前不供读取，同一Thread只留最近一份，
        超过上限时淘汰最早的。

        事务回滚时暂存的记录不会被确认：下一次`confirm_written`只接受与提交写入同一对象的Thread。

        Args:
            thread: 写入方归约出的Thread。
            written: 同一事务写下的投影原文、摘要与版本。
        """
        self._written[thread.thread_id] = (thread, written)
        self._written.move_to_end(thread.thread_id)
        while len(self._written) > self._max_threads:
            self._written.popitem(last=False)

    def confirm_written(self, thread: Thread) -> None:
        """提交成功后用写入方的Thread预填这份原字节的解析结果，提交后的第一次读取不再解析。

        流程：
        1. 取出该Thread暂存的写入；没有暂存、暂存的不是同一对象、或本缓存已停止预填时直接返回；
        2. 第1次及此后每第`check_every`次预填，先真正解析写入的原字节并与写入方的Thread逐层比较（
           `_round_trips`）；不同则停止预填并返回；
        3. 记录预填结果。
        依据是“解析写入的原字节得到的Thread与写入方的Thread逐层相同”；抽样核对发现不同时不预填、
        清掉该Thread的记录、记一条警告，并在本缓存的余下生命周期内停止预填，
        之后的读取都从原字节解析。

        Args:
            thread: 本次提交写入的Thread对象（必须与`stage_written`时是同一对象）。
        """
        staged = self._written.pop(thread.thread_id, None)
        if staged is None or staged[0] is not thread or self.prefill_mismatches:
            return
        written = staged[1]
        # `ordinal`是本次预填的序数，从0开始；序数为`check_every`的倍数时做往返核对。
        ordinal = self.prefills
        self.prefills += 1
        if ordinal % self._check_every == 0:
            self.prefill_checks += 1
            if not _round_trips(thread, written):
                self._stop_prefilling(thread)
                return
        self.record(thread.thread_id, written.snapshot_sha256, written.projection_version, thread)

    def _stop_prefilling(self, thread: Thread) -> None:
        """记下一次预填不一致：丢弃该Thread的解析记录和全部待确认写入，本缓存从此不再预填，
        并记一条警告。

        Args:
            thread: 核对不一致的Thread。
        """
        self.prefill_mismatches += 1
        self._entries.pop(thread.thread_id, None)
        self._written.clear()
        _LOGGER.warning(
            "projection prefill mismatch: thread=%s sequence=%s; prefill disabled",
            thread.thread_id,
            thread.sequence,
        )


def _round_trips(thread: Thread, written: WrittenProjection) -> bool:
    """真正解析写入的原字节（含版本内容与拒绝闭合校验），再与写入方的Thread逐层比较。

    Args:
        thread: 写入方归约出的Thread。
        written: 同一事务写下的投影原文与版本。

    Returns:
        解析与校验都通过且两者逐层相同（`identical`）时返回真；解析失败、
        校验失败或有任何差异时返回假。
    """
    try:
        parsed = Thread.model_validate_json(written.encoded)
        require_projection_content_version(parsed, written.projection_version)
        require_closed_rejections(parsed)
    except (ValueError, KernelError):
        return False
    return identical(parsed, thread)


def parse_projection(
    cache: ParsedProjectionCache | None,
    thread_id: UUID,
    encoded: str,
    snapshot_sha256: str,
    projection_version: int,
) -> Thread:
    """解析投影原文并校验版本内容与拒绝闭合；可用缓存跳过重复解析。

    解析是原字节的纯函数，摘要相同即结果相同，所以命中缓存时三步都跳过。
    结构不合法时抛出pydantic的`ValidationError`，由调用方映射为各自的稳定错误码；
    失败的结果不进缓存。

    流程：
    1. 给出缓存且摘要与版本命中时直接返回缓存里的Thread；
    2. 按最新合同解析原文；
    3. 核对内容没有超出声明的投影版本（`require_projection_content_version`）；
    4. 核对工具调用拒绝都已闭合；
    5. 给出缓存时记录结果。

    Args:
        cache: 进程内解析缓存；`None`时每次都解析。
        thread_id: 投影所属的Thread。
        encoded: 投影原文。
        snapshot_sha256: 调用方本次对`encoded`原字节算出的SHA-256（不在这里重算）。
        projection_version: 投影行或检查点声明的投影版本。

    Returns:
        解析并校验通过的Thread。

    Raises:
        pydantic.ValidationError: 原文结构不合法。
        KernelError: `publication_history_unproven`——内容超出声明的投影版本；
            以及拒绝未闭合时的错误码。
    """
    if cache is not None:
        cached = cache.parsed(thread_id, snapshot_sha256, projection_version)
        if cached is not None:
            return cached
    thread = Thread.model_validate_json(encoded)
    require_projection_content_version(thread, projection_version)
    require_closed_rejections(thread)
    if cache is not None:
        cache.record(thread_id, snapshot_sha256, projection_version, thread)
    return thread
