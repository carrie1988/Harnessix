"""规范JSON的SHA-256摘要：计划、审批、指纹等身份计算共用的一个函数。

同一个值无论在哪个模块计算，得到的摘要都相同：键排序、紧凑分隔符、不转义非ASCII字符。
持久化的指纹与审批绑定都依赖这一点，所以只有这一个实现。

不负责：文件内容摘要（按字节流计算，见各存储）和规范JSON的合法性校验（调用方保证可序列化）。
"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated

from pydantic import Field

# SHA-256 摘要的格式：64 位小写十六进制。
Revision = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def digest(value: object) -> str:
    """返回值按规范JSON编码后的SHA-256十六进制摘要。

    Args:
        value: 可JSON序列化的值；字典键按字典序排列后编码。

    Returns:
        64位小写十六进制字符串。

    Raises:
        TypeError: 值含有不能JSON序列化的对象。
        ValueError: 值含有NaN或无穷大以外的非法数值时由`json`抛出。
    """
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
