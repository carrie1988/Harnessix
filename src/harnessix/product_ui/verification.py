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

from harnessix.product_ui.read_only_commands import is_read_only_command
from harnessix.protocol.contracts import PublicItem, PublicToolCallContent, PublicToolResultContent

# 修改代码的工具；它们成功之后运行的检查才算数。
PATCH_TOOLS = ("apply_patch", "apply_patch_batch")
# 沙箱内命令、沙箱外命令（沙箱不可用时逐条审批，Windows与没有Seatbelt的macOS）与检查配置。
CHECK_TOOL_PREFIXES = ("exec_command.", "host_command.", "run_profile.")
# Windows的PowerShell命令在最后一条语句成功、而最后一个原生程序失败时写到stderr末尾的一行
# （product_config.native_shells.NATIVE_EXIT_NOTE，Beta Issue #27）。
_NATIVE_EXIT = re.compile(r"harnessix: the last native program exited with (-?\d+)")
# 摘要列出的命令条数上限：只保留最近的这些条，其余计入commands_omitted。
MAX_LISTED_COMMANDS = 50


@dataclass(frozen=True, slots=True)
class _Check:
    """一次检查：命令（没有cmd时是工具名）、是否通过、最后一个原生程序的非零退出码。

    由`_check`创建，只在本模块内使用；字段说明写在各字段上方的注释里。
    """

    # 命令文本（参数`cmd`）；参数里没有字符串`cmd`时为工具名。同一命令文本视为同一条检查。
    command: str
    # 有结果、结果为成功、且stderr末尾没有注明原生程序失败时为True；还没有结果时为False。
    passed: bool
    # stderr末尾注明的最后一个原生程序的退出码（Windows PowerShell，Beta Issue #27）；没有时为None。
    native: int | None
    # 是否算作检查；只读或只做搜索的命令为False。
    counted: bool

    def listed(self) -> dict[str, Any]:
        """生成摘要里列出的一条命令：命令、是否通过、是否算作检查；有原生程序的非零退出码时一并给出。

        Returns:
            含`command`、`passed`、`counted_as_check`的字典；`native`非零时另含`native_returncode`。
        """
        entry: dict[str, Any] = {
            "command": self.command,
            "passed": self.passed,
            "counted_as_check": self.counted,
        }
        if self.native:
            entry["native_returncode"] = self.native
        return entry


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
        `commands_omitted`）；有算数的检查时含`last_check`，失败时另含`failed_check`与可能的
        `last_native_returncode`。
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
        if call.tool in PATCH_TOOLS and result is not None and result.outcome == "succeeded":
            edited = True
            checks.clear()  # 之后的检查才算数
            commands.clear()
        elif call.tool.startswith(CHECK_TOOL_PREFIXES) and edited:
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
    检查中最近运行的一条（`failed_check`），以及它的最后一个原生程序的非零退出码（有时才记）。

    Args:
        checks: 每条算数检查命令最近一次的结果，按最近运行排序，不为空。

    Returns:
        要合并进摘要的键：`status`、`last_check`，失败时另有`failed_check`与可能的
        `last_native_returncode`。
    """
    conclusion: dict[str, Any] = {
        "status": "passed_after_last_edit",
        "last_check": list(checks)[-1],
    }
    failed = [check for check in checks.values() if not check.passed]
    if failed:
        conclusion.update(status="failed_after_last_edit", failed_check=failed[-1].command)
        if failed[-1].native:
            conclusion["last_native_returncode"] = failed[-1].native
    return conclusion


def _check(call: PublicToolCallContent, result: PublicToolResultContent | None) -> _Check:
    """把一次命令调用及其结果归成一条检查记录；还没有结果的调用按未通过处理。

    Args:
        call: 命令类工具调用。
        result: 它的结果；None表示还没有结果。

    Returns:
        检查记录；命令是只读或只做搜索的命令时`counted`为False，参数里没有字符串`cmd`时按工具名
        记为算数的检查。
    """
    command = call.arguments.get("cmd")
    native = _native_exit_code(result)
    # 命令本身成功、但其中最后一个原生程序失败（测试之后又打印了一行）不算通过。
    passed = result is not None and result.outcome == "succeeded" and not native
    if not isinstance(command, str):
        return _Check(call.tool, passed, native, counted=True)
    return _Check(command, passed, native, counted=not is_read_only_command(command))


def _native_exit_code(result: PublicToolResultContent | None) -> int | None:
    """取出命令stderr尾部注明的最后一个原生程序的退出码；没有时为None。

    Args:
        result: 命令的结果；None表示还没有结果。

    Returns:
        `diagnostic_preview.stderr.text`里最后一次匹配`_NATIVE_EXIT`的退出码；没有结果、没有
        stderr预览或没有匹配时为None。
    """

    output = None if result is None else result.output
    preview = output.get("diagnostic_preview") if isinstance(output, dict) else None
    stderr = preview.get("stderr") if isinstance(preview, dict) else None
    text = stderr.get("text") if isinstance(stderr, dict) else None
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
