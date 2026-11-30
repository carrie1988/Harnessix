"""可观测性：建立结构化日志上下文并过滤敏感字段。"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

# 当前上下文绑定的结构化日志字段（键为 `_ALLOWED_CONTEXT_KEYS` 之一，值已转成字符串）；
# None 表示没有绑定。随 `contextvars` 在任务之间各自独立传播。
_LOG_CONTEXT: ContextVar[dict[str, str] | None] = ContextVar("harnessix_log_context", default=None)
# 允许绑定进日志上下文的键；其余键被忽略，误传进来的凭据或正文不会写进日志。
_ALLOWED_CONTEXT_KEYS = frozenset(
    {"action_id", "tenant_id", "tool", "worker_id", "trace_id", "span_id"}
)


@contextmanager
def bind_log_context(**values: object) -> Iterator[None]:
    """在当前上下文绑定结构化日志字段并在退出时恢复。

    只接受`_ALLOWED_CONTEXT_KEYS`里的键；其余键和值为None的项被忽略，值一律转成字符串。
    嵌套使用时内层在外层之上叠加。绑定保存在`contextvars`里，随当前上下文传播。

    Args:
        **values: 要绑定的字段，键必须在 `_ALLOWED_CONTEXT_KEYS` 中才生效。

    Yields:
        None；在 `with` 块内写出的日志带上这些字段。
    """
    current = (_LOG_CONTEXT.get() or {}).copy()
    current.update(
        {
            key: str(value)
            for key, value in values.items()
            if key in _ALLOWED_CONTEXT_KEYS and value is not None
        }
    )
    token = _LOG_CONTEXT.set(current)
    try:
        yield
    finally:
        _LOG_CONTEXT.reset(token)


def trace_log_fields(trace_context: str | None) -> dict[str, str]:
    """从W3C `traceparent`字符串取出日志关联字段。

    Args:
        trace_context: 形如`版本-trace_id-span_id-标志`的`traceparent`。

    Returns:
        含`trace_id`与`span_id`的字典；输入为None或不是四段时返回空字典。
    """
    if trace_context is None:
        return {}
    parts = trace_context.split("-")
    if len(parts) != 4:
        return {}
    return {"trace_id": parts[1], "span_id": parts[2]}


class JsonLogFormatter(logging.Formatter):
    """把日志记录格式化成单行JSON。

    固定字段是UTC时间、级别、Logger名和消息，再加上`bind_log_context`当前绑定的字段；
    记录带异常信息时附`exception`（格式化后的Traceback）。
    """

    def format(self, record: logging.LogRecord) -> str:
        """实现`logging.Formatter.format`；不能直接序列化的值用`str()`转换。

        Args:
            record: 标准库的日志记录。

        Returns:
            单行 JSON 文本，非 ASCII 字符原样保留。
        """
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        payload.update(_LOG_CONTEXT.get() or {})
        if record.exc_info is not None:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def configure_logging(*, level: str = "INFO", log_format: str = "json") -> None:
    """配置根Logger：把它的全部Handler换成一个写到stderr的Handler，并设置级别与格式。

    会清除根Logger上已有的Handler，只应在进程入口调用一次。

    Args:
        level: 标准库的日志级别名，不区分大小写。
        log_format: `json`使用`JsonLogFormatter`，`console`使用单行文本。

    Raises:
        ValueError: 级别或格式不受支持。
    """
    numeric_level = getattr(logging, level.upper(), None)
    if not isinstance(numeric_level, int):
        raise ValueError(f"不支持的日志级别：{level}")
    if log_format not in {"json", "console"}:
        raise ValueError("log_format 只能是 json 或 console")

    handler = logging.StreamHandler()
    if log_format == "json":
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(numeric_level)
