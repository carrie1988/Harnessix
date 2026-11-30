"""模型原文安全前缀扫描；跨增量窗口与全步骤预算不依赖网络等待时间。"""

from __future__ import annotations

from collections.abc import Callable

from harnessix.domain.errors import KernelError
from harnessix.secrets import publication


class SecretTextStep:
    """有限登记模式逐文本块检查，所有块共用输入字节和扫描工作预算。

    一个模型步骤用一个实例。每个文本块（`content_id`）各自保留末尾“最长模式长度减一”个
    字节不发出，直到后续增量证明它不是某个受保护值的开头；发现受保护的值时以
    `trusted_action_secret_leak`拒绝，已经返回的前缀不含该值的任何完整形式。
    一个步骤最多128个文本块、累计`MAX_SCAN_BYTES`字节。
    """

    def __init__(self, patterns: tuple[bytes, ...], ensure_open: Callable[[], None]) -> None:
        """绑定匹配模式与所属作用域的存活检查。

        Args:
            patterns: 作用域派生出的匹配模式。
            ensure_open: 每次调用前执行的检查；所属作用域已关闭时由它抛出异常。
        """
        self._patterns = patterns
        self._ensure_open = ensure_open
        # 最长模式的字节数；每个文本块保留末尾最多“这个值减一”个字节不发出。
        self._maximum = max(map(len, patterns), default=1)
        # 各个未结束文本块保留、尚未发出的尾部字节。
        self._pending: dict[str, bytes] = {}
        # 已经结束的文本块标识；结束后不能再追加。
        self._finished: set[str] = set()
        # 全步骤共用的资源计数器；检查点在每次调用时换成调用方给的那个。
        self._budget = publication._ScanBudget(lambda: None)
        self._closed = False

    def _prepare(self, content_id: str, checkpoint: Callable[[], None]) -> None:
        """每次调用的公共前置：确认作用域与步骤仍然可用、文本块未结束，并登记新的文本块。

        Args:
            content_id: 文本块标识。
            checkpoint: 本次调用的取消与期限检查点；换入预算后立即调用一次。

        Raises:
            KernelError: 所属作用域已关闭时为`trusted_action_secret_unavailable`；步骤已关闭或
                文本块已结束时为`trusted_action_output_mismatch`；新文本块使文本块总数达到 129
                个时为`trusted_action_output_limit`。
        """
        self._ensure_open()
        if self._closed or content_id in self._finished:
            raise KernelError("trusted_action_output_mismatch", "文本保护步骤已关闭或文本块已结束")
        self._budget.checkpoint = checkpoint
        checkpoint()
        if content_id not in self._pending:
            if len(self._pending) + len(self._finished) >= 128:
                self._budget.reject()
            self._pending[content_id] = b""

    def feed(self, content_id: str, text: str, *, checkpoint: Callable[[], None]) -> str:
        """实现`PublicTextStep.feed`：追加增量并返回可以安全发出的原文前缀。

        前缀总在完整的UTF-8码点处截断。

        Args:
            content_id: 文本块标识。
            text: 追加的增量文本。
            checkpoint: 本次调用的取消与期限检查点。

        Returns:
            新增的可以安全发出的原文前缀，可能为空串。

        Raises:
            KernelError: `trusted_action_secret_leak`，保留的文本里出现了受保护的值；
                `trusted_action_output_limit`，超过文本块数、字节或工作量上限（`text`不是
                `str`时也是这个错误码）；`trusted_action_output_mismatch`，步骤已关闭、
                文本块已结束，或文本不能按UTF-8编码。
        """
        self._prepare(content_id, checkpoint)
        remaining = publication.MAX_SCAN_BYTES - self._budget.size
        if type(text) is not str or len(text) > remaining:
            self._budget.reject()
        try:
            encoded = text.encode("utf-8")
        except UnicodeError:
            raise KernelError("trusted_action_output_mismatch", "文本保护输入无效") from None
        if len(encoded) > remaining:
            self._budget.reject()
        self._budget.size += len(encoded)
        pending = self._pending[content_id] + encoded
        self._budget.scan_bytes(pending, self._patterns, account_size=False)
        # 可以发出的字节数：保留末尾“最长模式长度减一”个字节，其余全部发出。
        boundary = max(0, len(pending) - self._maximum + 1)
        # 原文必须按完整UTF8码点发布；切入最后一个码点时只多保留最多三字节。
        try:
            prefix = pending[:boundary].decode("utf-8")
        except UnicodeDecodeError as error:
            boundary = error.start
            prefix = pending[:boundary].decode("utf-8")
        self._pending[content_id] = pending[boundary:]
        return prefix

    def finish(self, content_id: str, *, checkpoint: Callable[[], None]) -> str:
        """实现`PublicTextStep.finish`：最后检查一次保留的尾部并返回它；错误码同`feed`。

        Args:
            content_id: 文本块标识；从未追加过的文本块也可以结束，返回空串。
            checkpoint: 本次调用的取消与期限检查点。

        Returns:
            此前保留的尾部原文。
        """
        self._prepare(content_id, checkpoint)
        pending = self._pending[content_id]
        self._budget.scan_bytes(pending, self._patterns, account_size=False)
        del self._pending[content_id]
        self._finished.add(content_id)
        return pending.decode("utf-8")

    def close(self) -> None:
        """实现`PublicTextStep.close`：丢弃保留的文本与模式；可重复调用。"""
        self._pending.clear()
        self._finished.clear()
        self._patterns = ()
        self._closed = True
