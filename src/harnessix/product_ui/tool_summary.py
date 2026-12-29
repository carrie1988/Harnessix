"""把工具调用、结果和审批记录转成用户能直接看懂的一行说明。"""

from collections.abc import Callable, Mapping

from pydantic import JsonValue

from harnessix.protocol.contracts import (
    PublicApprovalRequestContent,
    PublicToolCallContent,
    PublicToolResultContent,
)
from harnessix.protocol.tool_names import EXECUTE, PLAN, RUN_IN_CONTAINER, RUN_ON_HOST, UNDO

# 一行说明里引用文字的最大长度，单位是Unicode字符；超出时截断并加省略号。
_MAX_TEXT = 160
type _Arguments = Mapping[str, JsonValue]
# 各工具的说明，参数的名称由 dcode 决定。
_DESCRIPTIONS: Mapping[str, Callable[[_Arguments], str]] = {
    EXECUTE: lambda given: f"运行（沙箱内）：{_short(_text(given, 'command'))}",
    RUN_ON_HOST: lambda given: f"运行（沙箱外）：{_short(_text(given, 'command'))}",
    RUN_IN_CONTAINER: lambda given: (
        f"运行（容器 {_text(given, 'profile')}）：{_short(_text(given, 'command')) or '固定检查'}"
    ),
    "write_file": lambda given: f"写入文件：{_path(given)}",
    "edit_file": lambda given: f"修改文件：{_path(given)}",
    "delete": lambda given: f"删除：{_path(given)}",
    UNDO: lambda given: f"撤销修改：{_path(given)}",
    "read_file": lambda given: f"读取 {_path(given)}",
    "ls": lambda given: f"查看目录 {_path(given)}",
    "glob": lambda given: f"查找文件 {_short(_text(given, 'pattern'))}",
    "grep": lambda given: f"搜索 “{_short(_text(given, 'pattern'))}”",
    "fetch_url": lambda given: f"打开网页 {_short(_text(given, 'url'))}",
    "web_search": lambda given: f"搜索网页 “{_short(_text(given, 'query'))}”",
    "search_tools": lambda given: f"查找 MCP 工具：{_short(_text(given, 'query'))}",
    "task": lambda given: f"交给子 Agent：{_short(_text(given, 'description'))}",
    "compact_conversation": lambda _: "压缩对话",
}
# 失败的说明。没有列出的显示工具给出的第一句话，并附原因码。
_FAILURES = {
    "process_nonzero_exit": "命令以非零状态退出",
    "process_timeout": "命令超时",
    "approval_rejected": "已拒绝",
    "stale_edit": "文件在审批期间被修改过，Agent 会重新读取再修改",
    "unknown": ("结果无法确认，这次操作可能已经执行；Harnessix 不会自动重做，请自己核对它的效果"),
}


def tool_call_text(content: PublicToolCallContent) -> str | None:
    """说明一次工具调用要做什么。

    Args:
        content: 工具调用。

    Returns:
        一行说明；更新计划的调用另有计划行，因此为 None。
    """
    if content.tool == PLAN:
        return None
    return describe_tool(content.tool, content.arguments)


def describe_tool(tool: str, arguments: _Arguments) -> str:
    """说明工具要做什么，对话记录与审批窗口共用。

    Args:
        tool: 工具名。
        arguments: 参数。

    Returns:
        一行说明；没有专门说明的工具为“调用 <工具名>”。
    """
    describe = _DESCRIPTIONS.get(tool)
    return describe(arguments) if describe else f"调用 {tool}"


def tool_result_text(content: PublicToolResultContent) -> str:
    """说明工具的结果。

    Args:
        content: 工具结果。

    Returns:
        一行说明，命令附退出码。
    """
    output = content.output
    code = output.get("returncode") if isinstance(output, dict) else None
    if content.outcome == "cancelled":
        return "已取消"
    if content.error is None:
        return "完成" if code is None else f"完成（退出码 {code}）"
    failure = content.error.code
    if failure == "process_nonzero_exit" and code is not None:
        return f"失败（退出码 {code}）"
    if known := _FAILURES.get(failure):
        return f"失败：{known}"
    if failure == "mcp_tool_error":
        return f"失败：MCP 工具返回了错误：{_short(_printable(content.error.message))}"
    return f"失败：{_short(_printable(content.error.message))}（{failure}）"


def approval_text(content: PublicApprovalRequestContent) -> str:
    """说明审批的结果。

    Args:
        content: 审批。

    Returns:
        一行说明。
    """
    decision = content.decision
    if decision is None:
        return "等待你审批（Ctrl+A）"
    verb = "已批准" if decision.outcome == "approved" else "已拒绝"
    return verb if not decision.reason else f"{verb}：{_short(decision.reason)}"


def _path(arguments: _Arguments) -> str:
    """取出参数中的路径。

    Args:
        arguments: 参数。

    Returns:
        路径，过长时截短。
    """
    return _short(_text(arguments, "file_path", "path"))


def _printable(text: str) -> str:
    """去掉换行与终端控制字符：内容可能来自第三方，不能改动用户的终端。

    Args:
        text: 文字。

    Returns:
        一行文字。
    """
    return " ".join("".join(mark if mark.isprintable() else " " for mark in text).split())


def _text(arguments: _Arguments, *keys: str) -> str:
    """按顺序取第一个值为非空字符串的参数。

    Args:
        arguments: 工具调用参数。
        *keys: 候选参数名，按优先顺序给出（不同工具用不同的名字表示同一含义）。

    Returns:
        第一个非空字符串值；都没有时为空字符串。
    """
    for key in keys:
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _short(text: str) -> str:
    """取第一行并截到`_MAX_TEXT`个字符；被截断或原文不止一行时加省略号。

    Args:
        text: 任意文字，例如命令或原因。

    Returns:
        去掉首尾空白后的第一行，最多`_MAX_TEXT`个字符，必要时以“…”结尾；全是空白时为空字符串。
    """
    line = text.strip().splitlines()[0] if text.strip() else ""
    more = len(line) > _MAX_TEXT or "\n" in text.strip()
    return line[:_MAX_TEXT] + ("…" if more else "")
