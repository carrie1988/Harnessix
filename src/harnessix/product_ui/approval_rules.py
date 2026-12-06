"""工作区的命令免询问规则（ADR 0128）：内置只读命令，加用户保存的“以后不再询问”前缀。

规则只对沙箱外命令（host_command.*）生效，保存在本机该工作区的状态目录里，不进入代码仓库；
`harnessix code approvals`可以查看和撤销。无人值守的exec不使用这些规则。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from harnessix.product_actions.command_rules import (
    ShellFamily,
    allowed_relative_path,
    read_only_paths,
    rule_label,
    rule_matches,
    rule_prefix,
    simple_command,
)
from harnessix.product_config.private_json import serialized_update, write_private_json
from harnessix.product_ui.interactions import PendingApproval

# 规则文件的格式版本；版本不符的文件按没有规则处理。
_SPEC_VERSION: Final = "harnessix.approval-rules/v1"
# 沙箱外命令工具名的前缀；只有这类工具的进程审批适用本模块的规则。
_HOST_COMMAND_PREFIX: Final = "host_command."
# 一个工作区最多读取和保存的规则条数（所有Shell合计）。
MAX_RULES: Final = 200
# 内置只读命令自动放行时写入审批记录的原因。
READ_ONLY_REASON: Final = "只读命令，无需询问（内置规则）"
# `rule_prefix`给出的前缀至多 3 个词；文件里为空或更长的前缀按损坏处理并跳过。
_MAX_PREFIX_WORD_COUNT: Final = 3


def rules_path(state_root: Path) -> Path:
    """给出工作区状态目录里保存命令规则的文件。

    Args:
        state_root: 工作区的状态目录。

    Returns:
        `<状态目录>/approval-rules.json`；不检查是否存在。
    """
    return state_root / "approval-rules.json"


def native_shell() -> ShellFamily:
    """给出本机命令所用的Shell语法族。

    Returns:
        Windows为`powershell`，其余为`posix`。
    """
    return "powershell" if os.name == "nt" else "posix"


def _entries(store: Path) -> list[Any]:
    """读出规则文件里的全部条目（各Shell的条目都在）。

    文件缺失、不是合法JSON、版本不符或没有规则列表时返回空列表，调用方按“没有规则”处理。

    Args:
        store: 规则文件路径。

    Returns:
        `rules`列表的原样内容（条目尚未校验）。
    """
    try:
        document = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(document, dict) or document.get("spec_version") != _SPEC_VERSION:
        return []
    entries = document.get("rules")
    return entries if isinstance(entries, list) else []


def load_rules(store: Path, shell: ShellFamily) -> tuple[tuple[str, ...], ...]:
    """读取当前Shell的规则；文件缺失或损坏都按没有规则处理，回到逐条询问。

    只读取文件里的前`MAX_RULES`条，其中不合法或属于其他Shell的条目逐条跳过；重复的前缀只保留
    第一次出现的那条。

    Args:
        store: 规则文件路径。
        shell: 要读取的Shell语法族。

    Returns:
        前缀元组，保持文件里的顺序；没有规则时为空元组。
    """
    rules: list[tuple[str, ...]] = []
    for entry in _entries(store)[:MAX_RULES]:
        prefix = _read_rule_prefix(entry, shell)
        if prefix is not None:
            rules.append(prefix)
    return tuple(dict.fromkeys(rules))


def _read_rule_prefix(entry: Any, shell: ShellFamily) -> tuple[str, ...] | None:
    """读取规则文件里一条规则的前缀。

    条目不是对象、前缀不是 1 到 3 个非空字符串组成的列表，或规则属于其他Shell时返回None。

    Args:
        entry: 规则文件里的一条，内容不可信。
        shell: 当前Shell语法族。

    Returns:
        前缀的词元组；条目不合法或属于其他Shell时为None。
    """
    prefix = entry.get("prefix") if isinstance(entry, dict) else None
    if (
        isinstance(prefix, list)
        and 1 <= len(prefix) <= _MAX_PREFIX_WORD_COUNT
        and all(isinstance(word, str) and word for word in prefix)
        and entry.get("shell") == shell
    ):
        return tuple(prefix)
    return None


def save_rules(store: Path, shell: ShellFamily, rules: tuple[tuple[str, ...], ...]) -> None:
    """替换`shell`这一种Shell的规则并原子写回文件（仅当前用户可读写）；其他Shell的条目原样保留。

    规则按Shell种类保存：写入的是传入的`rules`（每条记为`shell`的规则），再接上文件里其他Shell已有的条目，
    合起来最多保留`MAX_RULES`条，超出的部分丢弃。调用方应在`serialized_update(store)`内读出、修改再写回。

    Args:
        store: 规则文件路径。
        shell: 这些规则所属的Shell语法族。
        rules: 这一种Shell的全部规则（替换原有的）。

    Raises:
        OSError: 写入失败；原文件保持不变。
    """
    entries: list[Any] = [{"prefix": list(prefix), "shell": shell} for prefix in rules]
    entries += [
        entry
        for entry in _entries(store)
        if isinstance(entry, dict) and entry.get("shell") != shell
    ]
    write_private_json(store, {"spec_version": _SPEC_VERSION, "rules": entries[:MAX_RULES]})


def host_command(pending: PendingApproval) -> str | None:
    """取出沙箱外命令审批里的命令文本。

    Args:
        pending: 当前待决审批。

    Returns:
        进程审批且工具名以`host_command.`开头时，参数里`cmd`的字符串；其他审批、参数不是JSON
        对象或没有字符串`cmd`时为None。
    """

    if pending.approval_type != "process" or not pending.tool.startswith(_HOST_COMMAND_PREFIX):
        return None
    try:
        arguments = json.loads(pending.arguments_json)
    except ValueError:
        return None
    cmd = arguments.get("cmd") if isinstance(arguments, dict) else None
    return cmd if isinstance(cmd, str) else None


@dataclass(slots=True)
class CommandRules:
    """一个工作区的免询问判定：先看内置只读命令，再看用户保存的前缀。

    由`cli._open_interface`为当前工作区创建，交给`ApprovalAutomation`；每次判定都重新读规则
    文件，所以`approvals --remove`撤销的规则立即生效。

    Attributes:
        workspace: 工作区目录；只读命令涉及的路径必须解析后仍在它里面。
        store: 规则文件路径（`rules_path(状态目录)`）。
        shell: 命令的Shell语法族；默认按本机平台。
    """

    workspace: Path
    store: Path
    shell: ShellFamily = field(default_factory=native_shell)

    def reason(self, cmd: str) -> str | None:
        """可以不询问时返回写入审批记录的原因；否则返回None。

        流程：
        1. 命令不是单条简单命令（有串联、重定向、子命令等）时不放行；
        2. 是内置只读命令、且涉及的每个路径解析符号链接后仍在工作区内并且不是敏感文件时放行；
        3. 与用户保存的某个前缀匹配时放行。

        Args:
            cmd: 沙箱外命令的文本。

        Returns:
            只读命令为`READ_ONLY_REASON`；匹配保存的规则时为“匹配你保存的规则：<规则>”；
            否则为None。
        """

        words = simple_command(cmd, self.shell)
        if words is None:
            return None
        paths = read_only_paths(words, self.shell)
        if paths is not None and all(self._stays_inside(path) for path in paths):
            return READ_ONLY_REASON
        for prefix in load_rules(self.store, self.shell):
            if rule_matches(prefix, words, self.shell):
                return f"匹配你保存的规则：{rule_label(prefix)}"
        return None

    def offer(self, cmd: str) -> tuple[str, ...] | None:
        """给出批准这条命令时可以一并保存的前缀；复合命令与危险命令没有。

        Args:
            cmd: 沙箱外命令的文本。

        Returns:
            至多3个词的前缀；不是简单命令或`rule_prefix`判定不能保存时为None。
        """

        words = simple_command(cmd, self.shell)
        return None if words is None else rule_prefix(words, self.shell)

    def remember(self, prefix: tuple[str, ...]) -> None:
        """保存一条“以后不再询问”的前缀；已经有这一条时不重复写。

        Args:
            prefix: `offer`给出的前缀。

        Raises:
            OSError: 读写规则文件失败（含跨进程锁忙）。
        """
        # 同一工作区开着几个会话时，各自保存的规则逐个合并，不互相覆盖。
        with serialized_update(self.store):
            rules = load_rules(self.store, self.shell)
            if prefix not in rules:
                save_rules(self.store, self.shell, (*rules, prefix))

    def _stays_inside(self, path: str) -> bool:
        """判断路径解析符号链接后仍在工作区内，且不落到敏感文件上；文本判断看不到符号链接。

        这一步防止只读命令经工作区里的符号链接读到工作区外或敏感文件（如`.env`与密钥文件）。

        Args:
            path: 只读命令里出现的路径，相对工作区或绝对路径。

        Returns:
            含通配符时为True（只有列出名称的命令允许通配符，由`read_only_paths`保证）；解析后
            在工作区内且`allowed_relative_path`允许时为True；解析失败或在工作区外时为False。
        """

        if any(ch in "*?[]" for ch in path):
            return True  # 只有列出名称的命令允许通配符
        try:
            root = Path(os.path.realpath(self.workspace))
            relative = Path(os.path.realpath(root / path)).relative_to(root)
        except (OSError, ValueError):
            return False
        return allowed_relative_path(relative.as_posix())
