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
    if not _is_known_review(summary):
        return None
    if not body.endswith(b"\n") or summary.get("record_type") != "summary":
        raise ValueError("完整审阅记录无效")
    review = _ReconstructedReview()
    # 最后一个元素是结尾换行之后的空串，不是记录。
    for line in lines[1:-1]:
        checkpoint()
        review.add(json.loads(line))
    _complete_summary(
        summary, review.entries, bool(review.chunks), review.size, review.digest.hexdigest()
    )
    checkpoint()
    return "".join(review.chunks)


def _is_known_review(summary: object) -> bool:
    """首行是否是声明了`_VERSIONS`中某个审阅格式的对象。"""
    return (
        type(summary) is dict
        and type(summary.get("spec_version")) is str
        and summary["spec_version"] in _VERSIONS
    )


class _ReconstructedReview:
    """逐条累积首行之后的审阅记录，重建diff原文。

    记录必须先是从0连续编号的`entry`，再是从0连续编号的`text`；出现第一条`text`之后不能再有
    `entry`。原文的UTF-8字节数边累积边限制，同时计算SHA-256。

    Attributes:
        entries: 已接受的`entry`记录数，即文件数。
        size: 已重建原文的UTF-8字节数。
        chunks: 按顺序排列的原文片段。
        digest: 已重建原文的SHA-256。
    """

    def __init__(self) -> None:
        self.entries = 0
        self.size = 0
        self.chunks: list[str] = []
        self.digest = hashlib.sha256()

    def add(self, record: object) -> None:
        """接受下一条记录。

        Raises:
            ValueError: 记录不是对象、编号不连续、顺序不对，或原文超过`MAX_ARTIFACT_BYTES`。
        """
        if type(record) is not dict:
            raise ValueError("完整审阅记录无效")
        if record.get("record_type") == "entry" and not self.chunks:
            self._add_entry(record)
        elif record.get("record_type") == "text":
            self._add_text(record)
        else:
            raise ValueError("完整审阅顺序无效")

    def _add_entry(self, record: dict[str, object]) -> None:
        """接受一条`entry`：它的`index`必须等于已接受的条目数。"""
        if type(record.get("index")) is not int or record["index"] != self.entries:
            raise ValueError("完整审阅索引无效")
        self.entries += 1

    def _add_text(self, record: dict[str, object]) -> None:
        """接受一条`text`：追加原文片段，累计字节数并更新摘要。"""
        text = _text_chunk(record, len(self.chunks))
        encoded = text.encode("utf-8", "strict")
        self.size += len(encoded)
        if self.size > MAX_ARTIFACT_BYTES:
            raise ValueError("完整审阅正文超限")
        self.chunks.append(text)
        self.digest.update(encoded)


def _complete_summary(
    summary: dict[str, object], entries: int, has_chunks: bool, size: int, sha256: str
) -> None:
    """完整审阅元数据必须对应重建原文，不能以MAC正确替代当前保护验证。

    首行必须声明`complete`为True；声明的文件数是1到256之间且等于`entry`记录数；声明的UTF-8
    字节数与SHA-256都与重建出的非空原文一致。
    """
    file_count_matches = (
        type(summary.get("file_count")) is int
        and 1 <= entries <= 256
        and entries == summary["file_count"]
    )
    text_matches = (
        type(summary.get("diff_utf8_bytes")) is int
        and size == summary["diff_utf8_bytes"]
        and sha256 == summary.get("diff_sha256")
    )
    if not (has_chunks and summary.get("complete") is True and file_count_matches and text_matches):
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
