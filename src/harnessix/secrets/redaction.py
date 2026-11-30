"""Secret解析与脱敏：在输出、异常和审计边界替换Secret字节模式。"""

from __future__ import annotations

import base64
import json
import shlex
from urllib.parse import quote_from_bytes

from harnessix.domain.errors import KernelError

# 替换受保护值的占位符，原样写入脱敏后的输出。
REDACTION_MARKER = b"[REDACTED]"
# 可脱敏值的最小长度，单位字节：4。短于它的值无法安全脱敏，登记时以
# `secret_redaction_unsafe`拒绝。
MIN_REDACTABLE_SECRET_BYTES = 4
# 一组值派生出的模式总数上限：256 个；流式脱敏对每个位置逐一比较全部模式，模式越多越慢。
MAX_REDACTION_PATTERNS = 256


def secret_patterns(values: tuple[bytes, ...]) -> tuple[bytes, ...]:
    """由受保护的值派生出全部匹配模式：原值加上它在输出里常见的编码形式。

    每个值派生：原字节；标准与URL安全的Base64（带与不带填充）；大小写十六进制；百分号编码
    及其整体转小写的形式；值是合法UTF-8时再加JSON字符串转义形式与shell引用形式。

    Args:
        values: 受保护的原值。

    Returns:
        去重后的模式，按长度从长到短排列，保证替换时优先匹配最长的形式。

    Raises:
        KernelError: `secret_redaction_unsafe`，某个值短于`MIN_REDACTABLE_SECRET_BYTES`，
            或模式总数超过`MAX_REDACTION_PATTERNS`。
    """
    patterns: set[bytes] = set()
    for value in values:
        if len(value) < MIN_REDACTABLE_SECRET_BYTES:
            raise KernelError("secret_redaction_unsafe", "Secret过短，无法安全脱敏")
        patterns.add(value)
        encoded_base64 = base64.b64encode(value)
        encoded_urlsafe = base64.urlsafe_b64encode(value)
        patterns.update(
            {
                encoded_base64,
                encoded_base64.rstrip(b"="),
                encoded_urlsafe,
                encoded_urlsafe.rstrip(b"="),
                value.hex().encode("ascii"),
                value.hex().upper().encode("ascii"),
            }
        )
        encoded = quote_from_bytes(value, safe="").encode("ascii")
        patterns.add(encoded)
        patterns.add(encoded.lower())
        try:
            text = value.decode("utf-8")
            patterns.add(json.dumps(text, ensure_ascii=False)[1:-1].encode("utf-8"))
            patterns.add(shlex.quote(text).encode("utf-8"))
        except UnicodeError:
            pass
    patterns.discard(b"")
    if len(patterns) > MAX_REDACTION_PATTERNS:
        raise KernelError("secret_redaction_unsafe", "Secret脱敏模式超过上限")
    return tuple(sorted(patterns, key=lambda item: (-len(item), item)))


class StreamingSecretRedactor:
    """保留最长模式窗口，确保跨输出块的Secret不会提前发布。

    用法：对每个输出块调用`feed`并发出返回值，流结束时调用一次`finish`发出剩余部分。
    内部最多缓存“最长模式长度减一”个字节；实例有状态，一条输出流用一个，不跨线程共享。
    """

    def __init__(self, values: tuple[bytes, ...]) -> None:
        """由受保护的值派生模式，准备空缓存。

        Args:
            values: 受保护的原值；为空元组时脱敏器原样放行全部输入。

        Raises:
            KernelError: 派生模式失败时为`secret_redaction_unsafe`（见`secret_patterns`）。
        """
        self._patterns = secret_patterns(values) if values else ()
        # 最长模式的字节数；缓存不足这个长度时不输出，以免把模式的开头提前发出。
        self._maximum = max((len(item) for item in self._patterns), default=1)
        # 尚未输出的字节。
        self._buffer = bytearray()
        self._closed = False

    def feed(self, data: bytes) -> bytes:
        """接收一个输出块，返回此刻可以安全发出的已脱敏字节（可能为空）。

        Args:
            data: 一个输出块。

        Returns:
            已脱敏、可以立即发出的字节；没有模式时就是`data`本身。

        Raises:
            KernelError: `secret_redaction_closed`，已经`finish`；`secret_redaction_failed`，
                `data`不是`bytes`。
        """
        if self._closed:
            raise KernelError("secret_redaction_closed", "Secret脱敏器已经关闭")
        if type(data) is not bytes:
            raise KernelError("secret_redaction_failed", "Secret脱敏输入必须是bytes")
        if not self._patterns:
            return data
        self._buffer.extend(data)
        return self._drain(final=False)

    def finish(self) -> bytes:
        """结束流并返回缓存里剩余的已脱敏字节；之后不能再`feed`，重复调用返回空。

        Returns:
            缓存里剩余部分脱敏后的字节；已结束时为空字节串。
        """
        if self._closed:
            return b""
        self._closed = True
        return self._drain(final=True)

    def _drain(self, *, final: bool) -> bytes:
        """从缓存头部逐字节输出：头部是某个模式时整体换成占位符。

        非结束时只处理到缓存不足一个最长模式为止，剩下的可能是某个模式的开头，留到下一块。

        模式按长度从长到短比较，同一位置优先替换最长的形式。

        Args:
            final: 是否是流的结束；为真时处理完整个缓存。

        Returns:
            本次输出的已脱敏字节。
        """
        output = bytearray()
        while self._buffer and (final or len(self._buffer) >= self._maximum):
            matched = next(
                (pattern for pattern in self._patterns if self._buffer.startswith(pattern)), None
            )
            if matched is not None:
                del self._buffer[: len(matched)]
                output.extend(REDACTION_MARKER)
            else:
                output.append(self._buffer[0])
                del self._buffer[0]
        return bytes(output)


def redact_bytes(data: bytes, values: tuple[bytes, ...]) -> bytes:
    """一次性脱敏一段完整的字节；等价于对`StreamingSecretRedactor`先`feed`再`finish`。

    Args:
        data: 完整的字节。
        values: 受保护的原值；为空元组时原样返回。

    Returns:
        受保护值及其各种编码形式都替换为`[REDACTED]`后的字节。

    Raises:
        KernelError: 派生模式失败时为`secret_redaction_unsafe`；`data`不是`bytes`时为
            `secret_redaction_failed`。
    """
    redactor = StreamingSecretRedactor(values)
    return redactor.feed(data) + redactor.finish()
