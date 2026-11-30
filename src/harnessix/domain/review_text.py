"""已知完整审阅JSONL的原文重建，仅用于公开保护，不签发领域认证。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable

from harnessix.domain.artifact_pagination import MAX_ARTIFACT_BYTES

# 审阅首行`file_count`允许的最大值；`entry`记录数必须在 1 到这个值之间。
_MAX_REVIEW_FILE_COUNT = 256
# 每条`text`记录的`text`字段最多包含的字符数，与写入方`delivery.trusted_action_contracts`的
# `MAX_REVIEW_CHUNK_CHARACTERS`相同；`domain`不导入`delivery`，所以在这里另写一份。
_MAX_TEXT_CHUNK_CHARS = 3000
# 本模块能够重建原文的审阅格式，即首行`spec_version`允许的取值。
_REVIEW_SPEC_VERSIONS = {
    "harnessix.workspace-action-review/v1",
    # 保留文件权限代际（ADR 0068第2版）的Review：记录结构与v1相同，只是条目中的权限范围更宽。
    "harnessix.workspace-action-review/v2",
    "harnessix.product-git-action-review/v1",
}


def review_text_for_protection(body: bytes, *, checkpoint: Callable[[], None]) -> str | None:
    """从一份完整审阅Artifact的JSONL里重建diff原文，供公开保护对原文再检查一遍。

    只处理`_REVIEW_SPEC_VERSIONS`列出的审阅格式：首行是`summary`，随后是连续编号的`entry`记录，
    再是连续编号的`text`记录；重建出的原文必须与首行声明的文件数、UTF-8字节数和SHA-256一致。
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
    # 正文以换行结尾，`split`得到的最后一个元素是空串而不是记录，所以不参与循环。
    for line in lines[1:-1]:
        checkpoint()
        review.add_record(json.loads(line))
    _check_complete_summary(summary, review)
    checkpoint()
    return "".join(review.text_chunks)


def _is_known_review(summary: object) -> bool:
    """判断首行是否是对象，且它的`spec_version`属于`_REVIEW_SPEC_VERSIONS`。

    Args:
        summary: 首行解析出的JSON值。

    Returns:
        是已知审阅格式时返回True，否则返回False。
    """
    return (
        type(summary) is dict
        and type(summary.get("spec_version")) is str
        and summary["spec_version"] in _REVIEW_SPEC_VERSIONS
    )


class _ReconstructedReview:
    """按顺序接受首行之后的审阅记录，并重建diff原文。

    记录的顺序必须是：先是`index`从 0 连续编号的`entry`记录，再是`sequence`从 0 连续编号的
    `text`记录；出现第一条`text`记录之后再出现`entry`记录，即为顺序无效。每接受一条`text`记录，
    就累计原文的UTF-8字节数并更新SHA-256摘要。

    Attributes:
        entry_count: 已接受的`entry`记录数，即文件数。
        size: 已重建原文的UTF-8字节数。
        text_chunks: 按顺序排列的原文片段。
        text_sha256: 已重建原文的SHA-256摘要对象（`hashlib`对象，取十六进制值时调用`hexdigest`）。
    """

    def __init__(self) -> None:
        """创建空的重建状态：还没有接受任何记录。"""
        self.entry_count = 0
        self.size = 0
        self.text_chunks: list[str] = []
        self.text_sha256 = hashlib.sha256()

    def add_record(self, record: object) -> None:
        """接受下一条记录，按`record_type`交给`_add_entry`或`_add_text`。

        Args:
            record: 一行JSONL解析出的值。

        Raises:
            ValueError: 记录不是对象、编号不连续、顺序无效，或累计原文超过`MAX_ARTIFACT_BYTES`字节。
        """
        if type(record) is not dict:
            raise ValueError("完整审阅记录无效")
        if record.get("record_type") == "entry" and not self.text_chunks:
            self._add_entry(record)
        elif record.get("record_type") == "text":
            self._add_text(record)
        else:
            raise ValueError("完整审阅顺序无效")

    def _add_entry(self, record: dict[str, object]) -> None:
        """接受一条`entry`记录；记录的`index`不是整数或不等于已接受的条目数时抛出`ValueError`。

        Args:
            record: `record_type`为`entry`的记录。
        """
        if type(record.get("index")) is not int or record["index"] != self.entry_count:
            raise ValueError("完整审阅索引无效")
        self.entry_count += 1

    def _add_text(self, record: dict[str, object]) -> None:
        """接受一条`text`记录：追加原文片段，累计UTF-8字节数并更新摘要。

        累计字节数超过`MAX_ARTIFACT_BYTES`时抛出`ValueError`，片段不追加。

        Args:
            record: `record_type`为`text`的记录。

        Raises:
            ValueError: 记录不合规（见`_read_text_chunk`）、片段不是合法UTF-8可编码文本，或累计
                字节数超限时抛出。
        """
        text = _read_text_chunk(record, expected_sequence=len(self.text_chunks))
        encoded = text.encode("utf-8", "strict")
        self.size += len(encoded)
        if self.size > MAX_ARTIFACT_BYTES:
            raise ValueError("完整审阅正文超限")
        self.text_chunks.append(text)
        self.text_sha256.update(encoded)


def _check_complete_summary(summary: dict[str, object], review: _ReconstructedReview) -> None:
    """完整审阅元数据必须对应重建原文，不能以MAC正确替代当前保护验证。

    要求全部成立，否则抛出`ValueError`：重建出的原文非空；首行`complete`为True；`file_count`是
    整数，`entry`记录数在 1 到`_MAX_REVIEW_FILE_COUNT`之间且等于`file_count`；`diff_utf8_bytes`
    是整数且等于原文的UTF-8字节数；`diff_sha256`等于原文SHA-256的十六进制值。

    Args:
        summary: 首行`summary`记录。
        review: 已接受全部记录的重建状态。

    Raises:
        ValueError: 任一条件不满足时抛出。
    """
    has_text = bool(review.text_chunks)
    entry_count = review.entry_count
    is_file_count_consistent = (
        type(summary.get("file_count")) is int
        and 1 <= entry_count <= _MAX_REVIEW_FILE_COUNT
        and entry_count == summary["file_count"]
    )
    is_text_consistent = (
        type(summary.get("diff_utf8_bytes")) is int
        and review.size == summary["diff_utf8_bytes"]
        and review.text_sha256.hexdigest() == summary.get("diff_sha256")
    )
    is_complete = summary.get("complete") is True
    if not (has_text and is_complete and is_file_count_consistent and is_text_consistent):
        raise ValueError("完整审阅全文不一致")


def _read_text_chunk(record: dict[str, object], *, expected_sequence: int) -> str:
    """读出一条`text`记录的原文片段。

    记录的`sequence`必须是整数且等于`expected_sequence`，`text`必须是 1 到`_MAX_TEXT_CHUNK_CHARS`
    个字符的字符串，否则抛出`ValueError`。正文必须是连续原字符串；类型转换或省略不能隐藏完整
    保护材料。

    Args:
        record: `record_type`为`text`的记录。
        expected_sequence: 期望的`sequence`，等于已接受的`text`记录数。

    Returns:
        记录里的原文片段。
    """
    text = record.get("text")
    if (
        type(record.get("sequence")) is not int
        or record["sequence"] != expected_sequence
        or type(text) is not str
        or not 1 <= len(text) <= _MAX_TEXT_CHUNK_CHARS
    ):
        raise ValueError("完整审阅正文无效")
    return text
