"""Secret解析与脱敏：输出离开受控边界前的泄露检查与结构化脱敏。"""

from __future__ import annotations

import json

from pydantic import BaseModel, JsonValue

from harnessix.domain.errors import KernelError
from harnessix.secrets.redaction import REDACTION_MARKER, secret_patterns

# 一次脱敏最多遍历的JSON节点数，以及一次扫描（或单个字符串脱敏后）的字节上限；
# 超过时拒绝，不做部分检查。
# 一次`redact_json`最多遍历的JSON节点数：100000 个。
MAX_GUARD_NODES = 100_000
# 一次扫描的序列化结果、以及单个字符串脱敏后的UTF-8字节上限：16 MiB（16777216 字节）。
MAX_GUARD_BYTES = 16 * 1024 * 1024


class SecretLeakGuard:
    """持久化/模型/日志边界前的Canary防线；命中时阻断发布。

    构造时由受保护的值派生出匹配模式（原值及其常见编码，见`secret_patterns`）；实例只保存
    这些模式，不负责清零——传入的值由调用方管理。`values`为空时不做任何匹配。
    """

    def __init__(self, values: tuple[bytes, ...]) -> None:
        """由受保护的值派生匹配模式。

        Args:
            values: 受保护Secret明文的精确字节；为空元组时不做任何匹配。

        Raises:
            KernelError: 派生模式失败时为`secret_redaction_unsafe`（值短于 4 字节或模式过多）。
        """
        self._patterns = secret_patterns(values) if values else ()

    def assert_safe(self, value: object) -> None:
        """断言`value`序列化后不含任何受保护的值。

        Args:
            value: `bytes`按原样扫描；pydantic模型先转成JSON数据；其余按规范JSON序列化。

        Raises:
            KernelError: `secret_redaction_failed`，命中了某个模式、值无法序列化，或序列化
                结果超过`MAX_GUARD_BYTES`。
        """
        encoded = self._encode(value)
        if any(pattern in encoded for pattern in self._patterns):
            raise KernelError("secret_redaction_failed", "输出仍包含受保护Secret")

    def redact_json(self, value: JsonValue) -> JsonValue:
        """返回`value`的副本，其中字符串里出现的受保护值替换为`[REDACTED]`。

        只替换字符串值；键里出现受保护的值时直接拒绝。替换后再对整体的序列化结果做一次
        `assert_safe`，仍然命中（例如值以数字形式出现）就拒绝。

        Args:
            value: 待脱敏的JSON值；不会被修改。

        Returns:
            替换后的新JSON值，结构与`value`相同。

        Raises:
            KernelError: `secret_redaction_failed`，键含受保护的值、结构超过
                `MAX_GUARD_NODES`或64层深度、结果超过`MAX_GUARD_BYTES`，或替换后仍然命中。
        """
        # 已访问的节点数（单元素列表，供嵌套函数累加）。
        nodes = [0]

        def visit(item: JsonValue, depth: int) -> JsonValue:
            """返回`item`的脱敏副本；`depth`是当前层数，根为 0。"""
            nodes[0] += 1
            if nodes[0] > MAX_GUARD_NODES or depth > 64:
                raise KernelError("secret_redaction_failed", "结构化输出超过脱敏上限")
            if isinstance(item, str):
                result = self._redact(item.encode("utf-8"))
                return result.decode("utf-8")
            if isinstance(item, list):
                return [visit(child, depth + 1) for child in item]
            if isinstance(item, dict):
                if any(
                    any(pattern in key.encode("utf-8") for pattern in self._patterns)
                    for key in item
                ):
                    raise KernelError("secret_redaction_failed", "结构化输出键包含Secret")
                return {key: visit(child, depth + 1) for key, child in item.items()}
            return item

        result = visit(value, 0)
        self.assert_safe(result)
        return result

    def _redact(self, value: bytes) -> bytes:
        """把`value`里出现的每个模式替换为`[REDACTED]`，模式按从长到短的顺序依次替换。

        Args:
            value: 一个字符串值的UTF-8字节。

        Returns:
            替换后的字节。

        Raises:
            KernelError: 结果超过`MAX_GUARD_BYTES`时为`secret_redaction_failed`。
        """
        result = value
        for pattern in self._patterns:
            result = result.replace(pattern, REDACTION_MARKER)
        if len(result) > MAX_GUARD_BYTES:
            raise KernelError("secret_redaction_failed", "脱敏输出超过字节上限")
        return result

    @staticmethod
    def _encode(value: object) -> bytes:
        """把待扫描的值编码为字节：`bytes`原样，pydantic模型先转JSON数据，其余按规范JSON序列化。

        Args:
            value: 待扫描的值。

        Returns:
            用于查找模式的字节。

        Raises:
            KernelError: 值不能序列化（含NaN、非JSON类型）或结果超过`MAX_GUARD_BYTES`时为
                `secret_redaction_failed`。
        """
        if isinstance(value, bytes):
            encoded = value
        else:
            if isinstance(value, BaseModel):
                value = value.model_dump(mode="json", warnings="error")
            try:
                encoded = json.dumps(
                    value,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            except (TypeError, ValueError, UnicodeError):
                raise KernelError("secret_redaction_failed", "输出不能安全扫描") from None
        if len(encoded) > MAX_GUARD_BYTES:
            raise KernelError("secret_redaction_failed", "待扫描输出超过字节上限")
        return encoded
