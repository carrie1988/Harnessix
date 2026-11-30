"""OTLP/HTTP JSON与score-create事件的编码；不读文件、不发网络请求。"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from pydantic import JsonValue

# Span属性：属性名 → 字符串、整数或布尔值；由`attributes`编码为OTLP JSON的键值列表。
# 投影只写白名单属性，取值来自合同字段。
Attributes = dict[str, str | int | bool]


def identifier(*parts: str) -> str:
    """用域分隔的证据身份生成稳定标识，不包含操作者凭据。

    以NUL字符连接各部分后取SHA-256：第一部分是带版本的用途标签（例如`evalkit.trace/v1`），
    使不同用途的标识即使其余部分相同也不会相撞；各部分来自合同字段，不含NUL字符，
    因此连接方式不会产生歧义。输入相同时输出永远相同，重发得到相同的身份。

    Args:
        *parts: 用途标签与证据身份，例如报告摘要、组别ID、槽位编号的十进制字符串。

    Returns:
        64 个小写十六进制字符。Trace ID取前 32 个、Span ID取前 16 个，实验、数据集与
        条目ID使用完整值。
    """
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


def attributes(values: Attributes) -> list[JsonValue]:
    """按OTLP JSON类型编码白名单属性，整数使用协议要求的十进制字符串。

    布尔值先于整数判断（Python的`bool`是`int`的子类），编码为`boolValue`；整数编码为
    `intValue`十进制字符串；其余（字符串）编码为`stringValue`。

    Args:
        values: 要编码的属性。

    Returns:
        `{"key": 属性名, "value": {类型键: 值}}`的列表，顺序与`values`相同。
    """
    result: list[JsonValue] = []
    for key, value in values.items():
        encoded: dict[str, JsonValue]
        if isinstance(value, bool):
            encoded = {"boolValue": value}
        elif isinstance(value, int):
            encoded = {"intValue": str(value)}
        else:
            encoded = {"stringValue": value}
        result.append({"key": key, "value": encoded})
    return result


def _nanoseconds(value: datetime) -> str:
    """把带时区的时间换算为Unix纪元起的纳秒数。

    只用整数运算（天、秒、微秒分别换算后相加），不经过浮点数，避免大数值的精度损失。

    Args:
        value: 带时区的时间。

    Returns:
        纳秒数的十进制字符串（OTLP JSON以字符串表示64位整数）。
    """
    delta = value - datetime(1970, 1, 1, tzinfo=UTC)
    return str((delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1000)


def span(
    trace_id: str,
    span_id: str,
    name: str,
    started_at: datetime,
    completed_at: datetime,
    ok: bool,
    metadata: Attributes,
    parent_span_id: str | None = None,
) -> dict[str, JsonValue]:
    """一个真实证据窗口的Span，不生成虚构的逐模型调用。

    Args:
        trace_id: Trace ID，32 个小写十六进制字符。
        span_id: Span ID，16 个小写十六进制字符。
        name: Span名称，例如试次根Span的`evalkit.trial`或步骤名称。
        started_at: 开始时间（带时区）。
        completed_at: 结束时间（带时区）。
        ok: 为真时状态码为 1（OK），为假时为 2（ERROR）。
        metadata: Span属性，见`attributes`。
        parent_span_id: 父Span ID；`None`或空字符串表示这是Trace的根Span，不写`parentSpanId`。

    Returns:
        OTLP JSON的Span对象，`kind`固定为 1（INTERNAL）。
    """
    parent: dict[str, JsonValue] = {"parentSpanId": parent_span_id} if parent_span_id else {}
    return {
        "traceId": trace_id,
        "spanId": span_id,
        **parent,
        "name": name,
        "kind": 1,
        "startTimeUnixNano": _nanoseconds(started_at),
        "endTimeUnixNano": _nanoseconds(completed_at),
        "attributes": attributes(metadata),
        "status": {"code": 1 if ok else 2},
    }


def score_events(
    trace_id: str, span_id: str, values: dict[str, float | str], timestamp: datetime
) -> list[dict[str, JsonValue]]:
    """评分身份和时间固定于源证据，重发不会创建新的评分。

    每个评分的ID由Trace ID与评分名称派生；字符串值为类别评分（`CATEGORICAL`），
    数值为数值评分（`NUMERIC`）；环境固定为`evaluation`。

    Args:
        trace_id: 评分所属的Trace ID。
        span_id: 评分挂靠的Observation（试次根Span）ID。
        values: 评分名称 → 值，名称在一个Trace内唯一。
        timestamp: 评分时间（带时区）；投影取试次窗口的结束时间（试次没有记录结束时间时
            取报告窗口），时间来自证据，重发时不变。

    Returns:
        每个评分一个事件正文（含`timestamp`），顺序与`values`相同。
    """
    return [
        {
            "id": identifier("evalkit.score/v1", trace_id, name),
            "traceId": trace_id,
            "observationId": span_id,
            "name": name,
            "dataType": "CATEGORICAL" if isinstance(value, str) else "NUMERIC",
            "value": value,
            "timestamp": timestamp.isoformat(),
            "environment": "evaluation",
        }
        for name, value in values.items()
    ]
