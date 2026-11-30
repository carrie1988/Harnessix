"""Artifact的规模上限与分页规则。

写入方（发布前预检）、读取方（分页）和客户端（审批时读取完整diff）必须使用同一组边界，
所以集中放在领域层；`artifacts`与`protocol`都从这里取值。
"""

from __future__ import annotations

from typing import Final

# 一个Artifact正文的上限：总字节数与记录（行）数。
MAX_ARTIFACT_BYTES: Final = 1024 * 1024
MAX_ARTIFACT_RECORDS: Final = 10000
# 一页正文的字节上限；单条记录连同换行符也必须放得进一页，否则无法分页读出。
MAX_PAGE_BYTES: Final = 24 * 1024

# 客户端为审批读取完整diff时的预算：每页请求的记录数、最多读取的页数、整次读取的期限（秒）。
ARTIFACT_PAGE_LIMIT: Final = 200
MAX_ARTIFACT_PAGES: Final = 50
ARTIFACT_READ_TIMEOUT_SECONDS: Final = 5.0


def paginate_artifact_lines(lines: list[str], offset: int, limit: int) -> tuple[str, int]:
    """从`offset`起取一页记录：最多`limit`条，且整页不超过`MAX_PAGE_BYTES`。

    记录在发布和读取时都已校验过单条放得进一页，因此`offset`未到末尾且`limit`不小于1时
    至少返回一条。

    Args:
        lines: Artifact的全部记录，不带换行符。
        offset: 本页第一条记录的下标。
        limit: 本页最多返回的记录数。

    Returns:
        页正文（每条记录后补一个换行符）和下一页的起始下标。
    """
    selected, size = [], 0
    for line in lines[offset : offset + limit]:
        encoded = len(line.encode()) + 1
        if size + encoded > MAX_PAGE_BYTES:
            break
        selected.append(line + "\n")
        size += encoded
    return "".join(selected), offset + len(selected)
