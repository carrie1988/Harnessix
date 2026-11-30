"""已知完整审阅JSONL的原文重建，仅用于公开保护，不签发领域认证。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable

from harnessix.domain.artifact_pagination import MAX_ARTIFACT_BYTES

_VERSIONS = {
    "harnessix.workspace-action-review/v1",
    # 保留文件权限代际（ADR 0068第2版）的Review：记录结构与v1相同，只是条目中的权限范围更宽。
    "harnessix.workspace-action-review/v2",
    "harnessix.product-git-action-review/v1",
}


def review_text_for_protection(body: bytes, *, checkpoint: Callable[[], None]) -> str | None:
    """从一份完整审阅Artifact的JSONL里重建diff原文，供公开保护对原文再检查一遍。

    只处理`_VERSIONS`列出的审阅格式：首行是`summary`，随后是连续编号的`entry`记录，再是连续
    编号的`text`记录；重建出的原文必须与首行声明的文件数、UTF-8字节数和SHA-256一致。
    各行自身的完整性与来源认证由Artifact层负责，不在这里验证。

    Args:
        body: Artifact的完整JSONL原字节。
        checkpoint: 取消或期限检查点，逐条记录调用。

    Returns:
        重建出的diff原文；首行为空或不是已知审阅格式时返回None，调用方只按普通JSONL保护。

    Raises:
        ValueError: 正文超限或不是合法的UTF-8与JSON，或声明为已知审阅格式但记录的结构、
            顺序、摘要与原文不一致。
    """
    checkpoint()
    if type(body) is not bytes or len(body) > MAX_ARTIFACT_BYTES:
        raise ValueError("审阅正文超限")
    lines = body.decode("utf-8", "strict").split("\n")
    if not lines[0]:
        return None
    summary = json.loads(lines[0])
    if (
        type(summary) is not dict
        or type(summary.get("spec_version")) is not str
        or summary["spec_version"] not in _VERSIONS
    ):
        return None
    if not body.endswith(b"\n") or summary.get("record_type") != "summary":
        raise ValueError("完整审阅记录无效")
    entries, size = 0, 0
    chunks: list[str] = []
    digest = hashlib.sha256()
    for line in lines[1:-1]:
        checkpoint()
        record = json.loads(line)
        if type(record) is not dict:
            raise ValueError("完整审阅记录无效")
        if record.get("record_type") == "entry" and not chunks:
            if type(record.get("index")) is not int or record["index"] != entries:
                raise ValueError("完整审阅索引无效")
            entries += 1
        elif record.get("record_type") == "text":
            text = _text_chunk(record, len(chunks))
            encoded = text.encode("utf-8", "strict")
            size += len(encoded)
            if size > MAX_ARTIFACT_BYTES:
                raise ValueError("完整审阅正文超限")
            chunks.append(text)
            digest.update(encoded)
        else:
            raise ValueError("完整审阅顺序无效")
    _complete_summary(summary, entries, bool(chunks), size, digest.hexdigest())
    checkpoint()
    return "".join(chunks)


def _complete_summary(
    summary: dict[str, object], entries: int, has_chunks: bool, size: int, sha256: str
) -> None:
    """完整审阅元数据必须对应重建原文，不能以MAC正确替代当前保护验证。"""
    if (
        not has_chunks
        or summary.get("complete") is not True
        or type(summary.get("file_count")) is not int
        or not 1 <= entries <= 256
        or entries != summary["file_count"]
        or type(summary.get("diff_utf8_bytes")) is not int
        or size != summary["diff_utf8_bytes"]
        or sha256 != summary.get("diff_sha256")
    ):
        raise ValueError("完整审阅全文不一致")


def _text_chunk(record: dict[str, object], sequence: int) -> str:
    """正文必须是连续原字符串；类型转换或省略不能隐藏完整保护材料。"""
    text = record.get("text")
    if (
        type(record.get("sequence")) is not int
        or record["sequence"] != sequence
        or type(text) is not str
        or not 1 <= len(text) <= 3000
    ):
        raise ValueError("完整审阅正文无效")
    return text
