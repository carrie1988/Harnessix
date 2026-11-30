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
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _ParsedProjection:
    """一份解析结果，连同它所来自的原字节摘要与投影版本。"""

    snapshot_sha256: str
    projection_version: int
    thread: Thread


@dataclass(frozen=True, slots=True)
class WrittenProjection:
    """写入事务写下的投影原文及其SHA-256与投影版本；摘要就是行内摘要与签名检查点所记的那个。"""

    encoded: str
    snapshot_sha256: str
    projection_version: int


class ParsedProjectionCache:
    """单个Store实例内的解析结果；每个Thread只留最近一份，超过上限淘汰最久未用的Thread。

    命中时多个读取方拿到同一个Thread对象：Thread及其内部模型都是冻结模型，读取方不得原地修改其中的
    JSON容器。
    """

    def __init__(
        self, max_threads: int = MAX_CACHED_THREADS, *, check_every: int | None = None
    ) -> None:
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
        """摘要与版本都与最近一份记录相同才返回其Thread。"""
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
        """记录刚由这份原字节解析并通过内容校验的Thread，替换该Thread的旧记录。"""
        self._entries[thread_id] = _ParsedProjection(snapshot_sha256, projection_version, thread)
        self._entries.move_to_end(thread_id)
        while len(self._entries) > self._max_threads:
            self._entries.popitem(last=False)

    def stage_written(self, thread: Thread, written: WrittenProjection) -> None:
        """写入事务内记下刚写入的投影；提交成功之前不供读取，同一Thread只留最近一份。"""
        self._written[thread.thread_id] = (thread, written)
        self._written.move_to_end(thread.thread_id)
        while len(self._written) > self._max_threads:
            self._written.popitem(last=False)

    def confirm_written(self, thread: Thread) -> None:
        """提交成功后用写入方的Thread预填这份原字节的解析结果，提交后的第一次读取不再解析。

        只预填与这次提交写入同一对象的记录。依据是“解析写入的原字节得到的Thread与写入方的Thread逐层
        相同”；抽样核对发现不同时不预填、清掉该Thread的记录、记一条诊断，并在本缓存的余下生命周期内
        停止预填，之后的读取都从原字节解析。
        """
        staged = self._written.pop(thread.thread_id, None)
        if staged is None or staged[0] is not thread or self.prefill_mismatches:
            return
        written = staged[1]
        ordinal = self.prefills
        self.prefills += 1
        if ordinal % self._check_every == 0:
            self.prefill_checks += 1
            if not _round_trips(thread, written):
                self._stop_prefilling(thread)
                return
        self.record(thread.thread_id, written.snapshot_sha256, written.projection_version, thread)

    def _stop_prefilling(self, thread: Thread) -> None:
        """记下一次预填不一致：丢弃该Thread的解析记录和全部待确认写入，本缓存从此不再预填。"""
        self.prefill_mismatches += 1
        self._entries.pop(thread.thread_id, None)
        self._written.clear()
        _LOGGER.warning(
            "projection prefill mismatch: thread=%s sequence=%s; prefill disabled",
            thread.thread_id,
            thread.sequence,
        )


def _round_trips(thread: Thread, written: WrittenProjection) -> bool:
    """真正解析写入的原字节（含版本内容与拒绝闭合校验），再与写入方的Thread逐层比较。"""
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
    """解析投影并校验版本内容与拒绝闭合；snapshot_sha256必须是调用方本次对encoded原字节算出的摘要。

    解析是原字节的纯函数，摘要相同即结果相同，所以命中缓存时三步都跳过。结构不合法时抛出
    pydantic的ValidationError，由调用方映射为各自的稳定错误码；失败的结果不进缓存。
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
