"""文件修改的预览：在执行之前算出改动，供用户审批，也用于事后撤销。"""

import difflib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from deepagents.backends.utils import perform_string_replacement

from harnessix.coding.machine import Machine

# 差异中每处改动前后保留的行数。
_CONTEXT_LINES = 3


@dataclass(frozen=True, slots=True)
class Edit:
    """对一个文件的修改。

    Attributes:
        path: 解析后的绝对路径。
        before: 修改前的内容；None 表示文件原来不存在。
        after: 修改后的内容；None 表示删除。
    """

    path: Path
    before: str | None
    after: str | None

    @property
    def kind(self) -> str:
        """改动类型，与差异附件中的名称一致。"""
        if self.before is None:
            return "added"
        return "deleted" if self.after is None else "modified"

    def reversed(self) -> Edit:
        """得出撤销它的修改。

        Returns:
            方向相反的修改。
        """
        return Edit(self.path, self.after, self.before)

    def diff(self, workspace: Path) -> str:
        """生成统一格式的差异。

        Args:
            workspace: 工作区，差异中显示相对它的路径。

        Returns:
            以 `diff --git` 开头的差异。
        """
        name = self.shown_path(workspace)
        lines = difflib.unified_diff(
            (self.before or "").splitlines(keepends=True),
            (self.after or "").splitlines(keepends=True),
            f"a/{name}" if self.before is not None else "/dev/null",
            f"b/{name}" if self.after is not None else "/dev/null",
            n=_CONTEXT_LINES,
        )
        body = "".join(line if line.endswith("\n") else f"{line}\n" for line in lines)
        return f"diff --git a/{name} b/{name}\n{body}"

    def shown_path(self, workspace: Path) -> str:
        """得出要显示的路径。

        Args:
            workspace: 工作区。

        Returns:
            工作区内的文件为相对路径，其余为绝对路径。
        """
        inside = self.path.is_relative_to(workspace)
        return str(self.path.relative_to(workspace) if inside else self.path)


def preview(machine: Machine, tool: str, arguments: Mapping[str, Any]) -> Edit | None:
    """算出一次修改文件的调用会带来的改动，不写入文件。

    Args:
        machine: 本机环境。
        tool: `write_file`、`edit_file` 或 `delete`。
        arguments: 模型给出的参数。

    Returns:
        改动；为 None 时说明调用会失败，或不是对单个文本文件的修改。前一种情况直接执行，
        由上游把原因告诉模型。
    """
    try:
        path = machine.writable_path(str(arguments.get("file_path", "")))
        before = content_of(path)
        after = _content_after(tool, arguments, before)
    except OSError, ValueError, RuntimeError:
        return None
    return None if before == after else Edit(path, before, after)


def content_of(path: Path) -> str | None:
    """读取文件，保留原来的换行符。

    Args:
        path: 文件路径。

    Returns:
        内容；文件不存在时为 None。
    """
    try:
        return path.read_bytes().decode()
    except FileNotFoundError:
        return None


def _content_after(tool: str, arguments: Mapping[str, Any], before: str | None) -> str | None:
    """计算修改后的内容。

    Args:
        tool: 工具名。
        arguments: 参数。
        before: 原来的内容。

    Returns:
        修改后的内容；删除时为 None。

    Raises:
        ValueError: 参数不完整、文件不存在或找不到要替换的文字。
    """
    if tool == "write_file":
        return str(arguments["content"])
    if before is None:
        raise ValueError("文件不存在")
    if tool == "delete":
        return None
    old, new = str(arguments["old_string"]), str(arguments["new_string"])
    replaced = perform_string_replacement(
        before, old, new, bool(arguments.get("replace_all", False))
    )
    if isinstance(replaced, str):
        raise ValueError(replaced)
    return replaced[0]
