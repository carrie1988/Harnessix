"""从发给模型的历史中提取各文件最近一次完整内容摘要，供提案阶段替模型补全Patch前置条件。

只读取宿主自己写入的成功工具结果（read_file、grep与Workspace Patch），不读取模型文本或调用参数：
摘要代表“模型最近一次被告知的该文件完整内容”。文件此后若被命令改动，摘要即过期，
Patch规划仍按它核对并照常拒绝。不做I/O，不签发任何授权。
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from uuid import UUID

from pydantic import JsonValue

from harnessix.thread.models import Item, ToolCallContent, ToolResultContent

# 一条文件观察：（相对 Workspace 的路径，完整内容的 SHA-256 十六进制摘要）；摘要为 None
# 表示该次结果说明文件已被删除，调用方据此移除这个路径的旧观察。
_Digest = tuple[str, str | None]


def observed_file_digests(history: Sequence[Item]) -> dict[str, str]:
    """按历史顺序汇总每个文件最近一次被宿主完整读取或写入后的内容摘要。

    流程：
    1. 按顺序遍历历史，遇到工具调用 Item 时记下调用 ID 对应的工具名；
    2. 遇到结果为`succeeded`的工具结果 Item 时，按工具名从结果中取出文件摘要
       （见`_result_digests`）；失败或取消的结果不算观察；
    3. 同一路径以最后一次观察为准；摘要为 None（文件已删除）时移除该路径。

    Args:
        history: 发给模型的历史 Item，按序号排列；可以为空。

    Returns:
        路径到 SHA-256 十六进制摘要的映射；路径是工具结果里的原样字符串。历史里没有可用
        观察时返回空字典。
    """
    tools: dict[UUID, str] = {}
    observed: dict[str, str] = {}
    for item in history:
        content = item.content
        if isinstance(content, ToolCallContent):
            tools[content.call_id] = content.tool
        elif isinstance(content, ToolResultContent) and content.outcome == "succeeded":
            for path, sha256 in _result_digests(tools.get(content.call_id), content.output):
                if sha256 is None:
                    observed.pop(path, None)
                else:
                    observed[path] = sha256
    return observed


def _result_digests(tool: str | None, output: JsonValue) -> Iterator[_Digest]:
    """从一个成功工具结果中取出它携带的全部文件观察。

    只认三种宿主工具：`read_file`的结果本身是一条记录；`grep`的每个命中各是一条记录；
    `apply_patch_batch`的每个变更各是一条记录。其他工具和非对象结果不产生观察。

    Args:
        tool: 结果对应调用的工具名；调用 Item 不在历史窗口里时为 None，此时不产生观察。
        output: 工具结果的`output`字段原值。

    Yields:
        结果中每条带`content_sha256`字段的记录对应的（路径，摘要）。
    """
    if not isinstance(output, dict):
        return
    if tool == "read_file":
        yield from _digest(output)
    elif tool == "grep":
        # 有Artifact时结果是{preview, artifact}；每个命中带同次完整读取的文件摘要。
        preview = output.get("preview", output)
        yield from _digests(preview.get("matches") if isinstance(preview, dict) else None)
    elif tool == "apply_patch_batch":
        yield from _digests(output.get("changes"))


def _digests(records: JsonValue) -> Iterator[_Digest]:
    """逐条取出一个记录列表中的文件观察。

    Args:
        records: 结果里的记录列表（`matches`或`changes`）；不是列表（包括 None）时不产生观察。

    Yields:
        列表中每条合格记录对应的（路径，摘要）。
    """
    for record in records if isinstance(records, list) else ():
        yield from _digest(record)


def _digest(record: JsonValue) -> Iterator[_Digest]:
    """从一条记录中取出文件观察；只认带`content_sha256`字段的记录。

    原字面量`grep`的命中没有完整内容摘要，不能当作对整个文件的观察，因此被跳过。

    Args:
        record: 工具结果中的一条记录。必须是对象且含`content_sha256`键；`path`必须是字符串，
            `content_sha256`必须是字符串或 None（None 表示文件已删除）。

    Yields:
        记录合格时产生一条（路径，摘要）；否则不产生任何值。
    """
    if not isinstance(record, dict) or "content_sha256" not in record:
        return
    path, sha256 = record.get("path"), record["content_sha256"]
    if isinstance(path, str) and (sha256 is None or isinstance(sha256, str)):
        yield path, sha256
