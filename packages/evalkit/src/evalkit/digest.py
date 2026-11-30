"""合同的规范JSON摘要：键排序、紧凑分隔、UTF-8，结果带算法前缀。"""

from __future__ import annotations

import hashlib
import json

from pydantic import BaseModel


def canonical_json(model: BaseModel) -> bytes:
    """把合同编码为规范JSON字节串，作为内容摘要的输入。

    流程：
    1. 以`model_dump(mode="json")`取出JSON兼容的数据（时间转为ISO 8601字符串，
       元组转为列表）；
    2. 按键排序、使用紧凑分隔符（`,`与`:`，不加空格）、保留非ASCII字符原样序列化；
    3. 编码为UTF-8字节串。

    两个合同实例的字段值相同时输出逐字节相同，与构造时传参的顺序无关。

    Args:
        model: 任意pydantic合同实例，例如`RunPlan`、`DatasetManifest`、`EvalRunReport`。

    Returns:
        规范JSON的UTF-8字节串。
    """
    data = model.model_dump(mode="json")
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def content_digest(model: BaseModel) -> str:
    """计算合同的内容摘要，用作计划、数据集清单与运行报告的身份。

    Args:
        model: 要计算摘要的pydantic合同实例。

    Returns:
        `sha256:`加上`canonical_json(model)`的SHA-256小写十六进制值（64 个十六进制字符），
        符合`evalkit.contracts.Digest`的格式。
    """
    return "sha256:" + hashlib.sha256(canonical_json(model)).hexdigest()


def bytes_digest(payload: bytes) -> str:
    """计算一段原始字节的摘要，用于登记和核对冻结制品。

    Args:
        payload: 制品文件的完整内容。

    Returns:
        `sha256:`加上`payload`的SHA-256小写十六进制值（64 个十六进制字符）。
    """
    return "sha256:" + hashlib.sha256(payload).hexdigest()
