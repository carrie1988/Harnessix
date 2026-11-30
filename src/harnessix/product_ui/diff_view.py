"""把审批差异Artifact（逐行JSON记录）整理成可以直接核对的文件清单和着色统一diff。"""

from __future__ import annotations

import json
from itertools import takewhile

from rich.text import Text

# 差异记录里文件变化种类到清单里的中文；不在表里的种类原样显示。
_KIND_TEXT = {"added": "新增", "modified": "修改", "deleted": "删除", "renamed": "重命名"}
# 事务会补建的父目录写在diff正文最前面，每个一行（ADR 0137）；界面把它们并入文件清单。
_NEW_DIRECTORY = "new directory "


def readable_diff(artifact_text: str) -> list[Text] | None:
    """返回逐行渲染结果；不是预期的记录格式时返回None，由调用方按原文显示。

    流程：
    1. 逐行解析JSON记录：`entry`记录进入文件清单，`text`记录按`sequence`收集diff正文；
    2. 正文按`sequence`排序拼接后拆行；开头连续的`new directory <路径>`行并入清单显示为
       “新建目录”，“共 N 个文件”只计文件；
    3. 其余正文经`_diff_lines`按文件分段并着色。

    Args:
        artifact_text: 差异Artifact的完整正文，每行一条JSON记录。

    Returns:
        渲染好的行：标题、文件清单、新建目录、空行，然后是diff正文；任一行不是JSON、缺少
        字段或类型不对，或者既没有文件也没有正文时返回None。
    """

    files: list[str] = []
    chunks: list[tuple[int, str]] = []
    try:
        for line in artifact_text.splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if record["record_type"] == "entry":
                entry = record["entry"]
                files.append(f"  {_KIND_TEXT.get(entry['kind'], entry['kind'])}  {entry['path']}")
            elif record["record_type"] == "text":
                chunks.append((int(record["sequence"]), str(record["text"])))
    except (ValueError, KeyError, TypeError):
        return None
    if not files and not chunks:
        return None
    lines = "".join(text for _, text in sorted(chunks)).splitlines()
    directories = list(takewhile(lambda line: line.startswith(_NEW_DIRECTORY), lines))
    header = [
        Text(f"共 {len(files)} 个文件：", style="bold"),
        *map(Text, files),
        *(Text(f"  新建目录  {line.removeprefix(_NEW_DIRECTORY)}") for line in directories),
        Text(""),
    ]
    return header + _diff_lines(lines[len(directories) :])


def _diff_lines(lines: list[str]) -> list[Text]:
    """每个文件以“── 路径 ──”开头；文件头里的diff/---/+++行与文件清单重复，不再显示。

    只跳过一个文件的`diff`行到首个`@@`行之间的文件头行；正文里以`---`开头的删除行照常显示。

    Args:
        lines: diff正文的各行，不含开头的新建目录行。

    Returns:
        着色后的行。
    """

    result: list[Text] = []
    # 为真表示处在一个文件的`diff`行与首个`@@`行之间（文件头）。
    in_header = False
    for line in lines:
        if line.startswith("diff "):
            result.append(Text(f"── {_diff_path(line)} ──", style="bold"))
            in_header = True
        elif in_header and line.startswith(("--- ", "+++ ", "index ", "new file", "deleted file")):
            continue
        else:
            in_header = in_header and not line.startswith("@@")
            result.append(_styled(line))
    return result


def _diff_path(line: str) -> str:
    """从`diff --git a/旧 b/新`一行取出路径；改名时显示“旧 → 新”。

    Args:
        line: 以`diff `开头的一行。

    Returns:
        新旧路径相同时为路径；不同时为“旧 → 新”；按空白拆分不足两段时原样返回这一行。
        路径里含空格时取最后两段，显示可能不完整。
    """
    parts = line.split()
    if len(parts) < 2:
        return line
    old, new = parts[-2].removeprefix("a/"), parts[-1].removeprefix("b/")
    return new if old == new else f"{old} → {new}"


def _styled(line: str) -> Text:
    """按统一diff的行首给一行着色：新增绿色、删除红色、`@@`区块头青色，其余不着色。

    Args:
        line: diff正文的一行。

    Returns:
        带样式的Rich文本。
    """
    if line.startswith("+"):
        return Text(line, style="green")
    if line.startswith("-"):
        return Text(line, style="red")
    if line.startswith("@@"):
        return Text(line, style="cyan")
    return Text(line)
