"""闭包的规范 JSON 与流式集合摘要；不访问宿主文件或持久状态。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence

from harnessix.workspace.contracts import WorkspaceResourceObservation

# 父目录闭包中单个Blob（Manifest或一个观察分块）的字节上限。
MAX_CLOSURE_BLOB_BYTES = 8 * 1024 * 1024
# 一个闭包全部Blob（Manifest加各分块）合计的字节上限。
MAX_CLOSURE_TOTAL_BYTES = 32 * 1024 * 1024


def canonical_bytes(value: object) -> bytes:
    """返回值的规范JSON编码：键排序、无多余空白、不转义非ASCII、拒绝NaN与无穷，按UTF-8编码。

    同一个值总得到同一串字节，摘要与“回读后再编码必须逐字节相同”的校验都依赖这一点。

    Args:
        value: 只含JSON可表示类型的值。

    Returns:
        UTF-8编码的规范JSON字节。

    Raises:
        ValueError: 值含NaN或无穷。
        TypeError: 值含不能编码为JSON的对象。
    """
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def canonical_digest(value: object) -> str:
    """计算值的规范JSON编码的SHA-256。

    Args:
        value: 只含JSON可表示类型的值。

    Returns:
        64 位小写十六进制摘要。

    Raises:
        ValueError: 值含NaN或无穷。
        TypeError: 值含不能编码为JSON的对象。
    """
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def observations_digest(
    observations: Sequence[WorkspaceResourceObservation],
    checkpoint: Callable[[], None],
) -> str:
    """流式计算观察列表的摘要，结果与对完整规范JSON数组求SHA-256逐字节一致。

    逐条把`[`、各条目的规范编码（条目之间加`,`）与`]`送入摘要，
    不必在内存里拼出包含全部长路径的完整正文；每条之前调用一次检查点。

    Args:
        observations: 观察列表，顺序决定摘要。
        checkpoint: 取消与时限检查；它抛出的异常原样传出。

    Returns:
        64 位小写十六进制摘要；空列表的摘要等于`[]`的SHA-256。

    Raises:
        PydanticSerializationError: 导出观察时出现序列化警告。
    """
    digest = hashlib.sha256(b"[")
    for index, observation in enumerate(observations):
        checkpoint()
        if index:
            digest.update(b",")
        digest.update(canonical_bytes(observation.model_dump(mode="json", warnings="error")))
    digest.update(b"]")
    return digest.hexdigest()
