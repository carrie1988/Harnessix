"""进程内已验证的Session链前缀缓存（ADR 0126）：游标读取只校验本次返回的事件。

职责：按Thread保存“第i个事件之后的链哈希与累计字节”，并绑定写入时的Publication Binding。
非职责：不验证MAC、不访问数据库、不落盘；前缀的可信来自调用方刚完成、并已与签名检查点比对的校验。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from uuid import UUID

# 最多为这么多个Thread保留已验证前缀；超出时淘汰最久未用的Thread。
MAX_CACHED_THREADS = 16


@dataclass(frozen=True, slots=True)
class VerifiedPrefix:
    """Thread事件链上第i个事件之后的已验证状态（i=0为空前缀）；不可变。

    Attributes:
        prefix_sha256: 到第i个事件为止的链前缀，64位小写十六进制。
        history_bytes: 到第i个事件为止事件原字节与Seal的累计字节数。
    """

    prefix_sha256: str
    history_bytes: int


class VerifiedPrefixCache:
    """单个Store实例内的已验证前缀；Binding变化即清空，超过上限淘汰最久未用的Thread。"""

    def __init__(self, max_threads: int = MAX_CACHED_THREADS) -> None:
        """创建一个空缓存，尚未绑定任何Binding。

        Args:
            max_threads: 最多为多少个Thread保留已验证前缀，默认`MAX_CACHED_THREADS`。
        """
        self._max_threads = max_threads
        self._binding: object | None = None
        self._chains: OrderedDict[UUID, list[VerifiedPrefix]] = OrderedDict()

    def prefix(self, binding: object, thread_id: UUID, sequence: int) -> VerifiedPrefix | None:
        """查找第`sequence`个事件之后的已验证前缀；命中时把该Thread标为最近使用。

        Args:
            binding: 本次读取使用的Publication Binding；与上次不是同一对象时先清空全部记录。
            thread_id: 要读取的Thread。
            sequence: 事件序号；0表示空前缀。

        Returns:
            记录里第`sequence`项；没有记录、`sequence`超出记录范围或Binding已变化时返回`None`。
        """
        self._bind(binding)
        chain = self._chains.get(thread_id)
        if chain is None or not 0 <= sequence < len(chain):
            return None
        self._chains.move_to_end(thread_id)
        return chain[sequence]

    def record(
        self, binding: object, thread_id: UUID, start: int, entries: list[VerifiedPrefix]
    ) -> None:
        """记录从第`start`个事件之后起连续的已验证前缀；与已有记录不衔接时忽略。

        记录结果是已有链的前`start`项加上`entries`；超过上限时淘汰最久未用的Thread。

        Args:
            binding: 本次验证使用的Publication Binding；与上次不是同一对象时先清空全部记录。
            thread_id: 被验证的Thread。
            start: `entries[0]`对应的事件序号；全量验证时为0。
            entries: 从第`start`个事件之后起每一步的已验证前缀，第0项是起点，非空。
        """
        self._bind(binding)
        chain = self._chains.get(thread_id, [])
        if start > 0 and (start >= len(chain) or chain[start] != entries[0]):
            return
        self._chains[thread_id] = chain[:start] + entries
        self._chains.move_to_end(thread_id)
        while len(self._chains) > self._max_threads:
            self._chains.popitem(last=False)

    def forget(self, thread_id: UUID) -> None:
        """丢弃该Thread的全部已验证前缀；它的下一次读取从链的根重新校验。

        Args:
            thread_id: 要丢弃记录的Thread；没有记录时不做任何事。
        """
        self._chains.pop(thread_id, None)

    def _bind(self, binding: object) -> None:
        """按对象身份比较Binding；换了Binding就清空全部记录，旧前缀不带到新的Binding之下。

        Args:
            binding: 本次调用使用的Publication Binding。
        """
        if binding is not self._binding:
            self._binding = binding
            self._chains.clear()
