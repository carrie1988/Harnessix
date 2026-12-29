"""一轮任务的完成证据：最后一次成功修改代码之后，是否运行过检查、结果如何。

`harnessix exec`的摘要与终端界面共用这一判断。模型的总结可能声称跑过测试而实际没有
（Beta Issue #9），这里只看这一轮里真正发生过的工具调用与结果。

一条检查失败后，只有同一条命令重新运行并通过才算解决；之后其他命令的成功（如清理临时文件）
不覆盖它（Beta Issue #36）。只读或只做搜索的命令（`read_only_commands`）不算检查；摘要另列出
最后一次修改之后运行的全部命令及结果（`commands_after_last_edit`），由使用方自行核对。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from harnessix.product_config.native_shells import NATIVE_EXIT_NOTE
from harnessix.product_ui.read_only_commands import is_read_only_command
from harnessix.protocol.contracts import PublicItem, PublicToolCallContent, PublicToolResultContent
from harnessix.protocol.tool_names import COMMANDS, EDITS

# 摘要列出的命令条数上限：只保留最近的这些条，其余计入commands_omitted。
MAX_LISTED_COMMANDS = 50
# PowerShell 命令本身成功、其中最后一个原生程序失败时，输出末尾的说明。
_NATIVE_EXIT = re.compile(re.escape(NATIVE_EXIT_NOTE) + r"(-?\d+)")


@dataclass(frozen=True, slots=True)
class _Check:
    """一条命令与它的结果。

    Attributes:
        command: 命令；内容相同的视为同一条检查。
        passed: 是否成功，没有结果时为 False。
        counted: 是否算作检查；只读取或搜索内容的命令不算。
        native: 命令本身成功，但其中最后一个原生程序失败时它的退出码；没有时为 None。
    """

    command: str
    passed: bool
    counted: bool
    native: int | None = None

    def listed(self) -> dict[str, Any]:
        """生成摘要中的一项。

        Returns:
            命令、是否通过、是否算作检查，以及原生程序的退出码（有时才有）。
        """
        listed = {
            "command": self.command,
            "passed": self.passed,
            "counted_as_check": self.counted,
        }
        return listed if self.native is None else {**listed, "native_returncode": self.native}


def verification_summary(items: Sequence[PublicItem]) -> dict[str, Any]:
    """完成证据：最后一次成功改代码之后是否运行过检查，以及检查有没有全部通过。

    `last_check`是最后运行的检查；`failed_check`是仍未通过的检查中最近运行的一条（失败时才有）。
    只读或只做搜索的命令不算检查，但与检查一起按运行顺序列在`commands_after_last_edit`里。

    `status`的取值：这一轮没有成功的修改时为`no_changes`；有修改但之后没有算数的检查时为
    `unverified`；之后的检查全部通过时为`passed_after_last_edit`；仍有未通过的检查时为
    `failed_after_last_edit`。返回字典的键顺序固定：`status`在最前，其后依次是命令列表、
    省略条数与检查结论，`harnessix exec`按这个顺序输出JSON。

    Args:
        items: 这一轮的全部公开Item，按出现顺序；只看其中的工具调用与工具结果。

    Returns:
        摘要字典：至少含`status`；有修改且之后运行过命令时含`commands_after_last_edit`（与可能的
        `commands_omitted`）；有算数的检查时含`last_check`，失败时另含`failed_check`。
    """
    evidence = _scan_after_last_edit(items)
    if not evidence.edited:
        return {"status": "no_changes"}
    summary: dict[str, Any] = {"status": "unverified"}
    summary.update(_listed_commands(evidence.commands))
    if not evidence.checks:
        return summary
    summary.update(_check_conclusion(evidence.checks))
    return summary


@dataclass(frozen=True, slots=True)
class _EditEvidence:
    """扫描一轮的工具调用得到的事实。

    Attributes:
        edited: 这一轮是否有成功的修改。
        checks: 最后一次修改之后每条算数的检查命令最近一次的结果，按最近运行的先后排列。
        commands: 最后一次修改之后运行的全部命令（含不算检查的只读命令），按运行顺序排列。
    """

    edited: bool
    checks: dict[str, _Check]
    commands: list[_Check]


def _scan_after_last_edit(items: Sequence[PublicItem]) -> _EditEvidence:
    """按调用顺序扫描工具调用，只保留最后一次成功修改之后运行的命令与检查。

    每遇到一次成功的修改，之前记下的命令与检查全部清空；修改之前运行的命令不记录。同一条检查
    命令再次运行时，新结果取代旧结果并移到最近的位置。

    Args:
        items: 这一轮的全部公开Item，按出现顺序。

    Returns:
        是否有成功修改、算数检查的最近结果（按最近运行排序）与全部命令。
    """
    # 按调用ID索引的工具结果；还没有结果的调用不在其中。
    results = {
        item.content.call_id: item.content
        for item in items
        if isinstance(item.content, PublicToolResultContent)
    }
    # 是否已经出现过成功的修改；之前的命令不记录。
    edited = False
    checks: dict[str, _Check] = {}
    commands: list[_Check] = []
    for item in items:
        call = item.content
        if not isinstance(call, PublicToolCallContent):
            continue
        result = results.get(call.call_id)
        if call.tool in EDITS and result is not None and result.outcome == "succeeded":
            edited = True
            checks.clear()  # 之后的检查才算数
            commands.clear()
        elif call.tool in COMMANDS and edited:
            check = _check(call, result)
            commands.append(check)
            if check.counted:
                checks.pop(check.command, None)
                checks[check.command] = check
    return _EditEvidence(edited=edited, checks=checks, commands=commands)


def _listed_commands(commands: list[_Check]) -> dict[str, Any]:
    """摘要里的命令列表：只列最近的`MAX_LISTED_COMMANDS`条，超出的条数记在`commands_omitted`。

    没有命令时返回空字典，摘要里不出现这两个键。

    Args:
        commands: 最后一次修改之后运行的全部命令，按运行顺序。

    Returns:
        `commands_after_last_edit`（最近的至多50条），超出时另含`commands_omitted`（更早的条数）。
    """
    if not commands:
        return {}
    listed: dict[str, Any] = {
        "commands_after_last_edit": [check.listed() for check in commands[-MAX_LISTED_COMMANDS:]]
    }
    if len(commands) > MAX_LISTED_COMMANDS:
        listed["commands_omitted"] = len(commands) - MAX_LISTED_COMMANDS
    return listed


def _check_conclusion(checks: dict[str, _Check]) -> dict[str, Any]:
    """由最后一次修改之后的检查得出结论：最近运行的检查记为`last_check`。

    全部通过时`status`为`passed_after_last_edit`；否则为`failed_after_last_edit`，并记下仍未通过的
    检查中最近运行的一条（`failed_check`）。

    Args:
        checks: 每条算数检查命令最近一次的结果，按最近运行排序，不为空。

    Returns:
        要合并进摘要的键：`status`、`last_check`，失败时另有`failed_check`，以及原生程序失败时的
        `last_native_returncode`。
    """
    conclusion: dict[str, Any] = {
        "status": "passed_after_last_edit",
        "last_check": list(checks)[-1],
    }
    failed = [check for check in checks.values() if not check.passed]
    if failed:
        conclusion.update(status="failed_after_last_edit", failed_check=failed[-1].command)
        if failed[-1].native is not None:
            conclusion["last_native_returncode"] = failed[-1].native
    return conclusion


def _check(call: PublicToolCallContent, result: PublicToolResultContent | None) -> _Check:
    """整理一条命令与它的结果。

    Args:
        call: 执行命令的调用。
        result: 结果；None 表示还没有。

    Returns:
        整理后的内容。
    """
    # 固定的检查没有命令，用配置的名称代替。
    given = call.arguments.get("command") or call.arguments.get("profile")
    command = str(given or call.tool)
    native = _native_exit_code(result)
    passed = result is not None and result.outcome == "succeeded" and native is None
    return _Check(command, passed, not is_read_only_command(command), native)


def _native_exit_code(result: PublicToolResultContent | None) -> int | None:
    """取出输出中注明的原生程序退出码。

    Args:
        result: 命令的结果；None 表示还没有。

    Returns:
        退出码；没有注明时为 None。
    """
    output = result.output if result else None
    text = output.get("output") if isinstance(output, dict) else None
    found = _NATIVE_EXIT.findall(text) if isinstance(text, str) else []
    return int(found[-1]) if found else None


def unverified_notice(items: Sequence[PublicItem]) -> str | None:
    """给出一轮已完成的任务该附带的提示：最后一次修改之后没有检查，或有检查没有通过；否则None。

    Args:
        items: 这一轮的全部公开Item。

    Returns:
        `unverified`时说明修改之后没有检查；`failed_after_last_edit`时说明哪条检查没有通过；
        其余（没有修改、检查全部通过）为None。
    """

    summary = verification_summary(items)
    if summary["status"] == "unverified":
        return (
            "本轮最后一次修改之后没有运行过测试或其他检查（只读或搜索命令不算）；"
            "回复里提到的检查结果不是在这些修改之后得到的，请自行确认"
        )
    if summary["status"] == "failed_after_last_edit":
        return (
            f"本轮最后一次修改之后有检查没有通过（{summary['failed_check']}），"
            "之后没有重新运行这条检查并通过；请先确认再使用这些修改"
        )
    return None
