"""`harnessix code approvals`：查看、撤销这个工作区保存的“以后不再询问”命令规则（ADR 0128）。"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from harnessix.product_actions.command_rules import rule_label
from harnessix.product_config.private_json import serialized_update
from harnessix.product_ui.approval_rules import load_rules, native_shell, rules_path, save_rules
from harnessix.product_ui.cli import _default_state_directory, _workspace
from harnessix.product_ui.errors import ProductUIError


def _parser() -> argparse.ArgumentParser:
    """构造`harnessix code approvals`的参数解析器：工作区（默认当前目录）、状态目录与`--remove`。

    Returns:
        新的解析器。
    """
    parser = argparse.ArgumentParser(
        prog="harnessix code approvals",
        description="查看或撤销这个工作区保存的“以后不再询问”命令规则",
    )
    parser.add_argument("workspace", nargs="?", default=".")
    parser.add_argument("--state-directory")
    parser.add_argument("--remove", type=int, metavar="序号", help="撤销列表中的第几条规则")
    return parser


def approvals_main(argv: Sequence[str]) -> None:
    """`harnessix code approvals`的入口：列出这个工作区保存的规则，或用`--remove 序号`撤销一条。

    Args:
        argv: 子命令之后的命令行参数。

    流程：
    1. 解析工作区，不可用时说明后以退出码2结束；
    2. 状态目录取`--state-directory`，否则按`harnessix code`的默认规则；
    3. 没有`--remove`时打印当前Shell的规则列表；
    4. 有`--remove`时在跨进程串行的读改写里删除这一条，只改当前Shell的规则，其他Shell的条目
       原样保留。

    Args:
        argv: 子命令之后的命令行参数。

    Raises:
        SystemExit: 退出码2——工作区不可用，或没有这个序号的规则。
        OSError: 读写规则文件失败（没有被捕获）。
    """
    # 1～2. 工作区与规则文件。
    arguments = _parser().parse_args(argv)
    try:
        workspace = _workspace(arguments.workspace)
    except ProductUIError as error:
        print(f"无法读取规则：{error.message}", file=sys.stderr)
        raise SystemExit(2) from None
    state_root = (
        Path(arguments.state_directory).absolute()
        if arguments.state_directory
        else _default_state_directory(workspace)
    )
    store, shell = rules_path(state_root), native_shell()
    # 3. 列出。
    if arguments.remove is None:
        print(rules_text(load_rules(store, shell)))
        return
    # 4. 撤销一条（序号从1开始）。
    with serialized_update(store):
        rules = load_rules(store, shell)
        if not 1 <= arguments.remove <= len(rules):
            print(f"没有第 {arguments.remove} 条规则；当前共 {len(rules)} 条。", file=sys.stderr)
            raise SystemExit(2)
        removed = rules[arguments.remove - 1]
        save_rules(store, shell, rules[: arguments.remove - 1] + rules[arguments.remove :])
    print(f"已撤销：{rule_label(removed)}。以后这类命令会重新询问。")


def rules_text(rules: tuple[tuple[str, ...], ...]) -> str:
    """生成列表的输出文字：带序号的规则与撤销办法；另说明内置的只读命令不询问且不能撤销。

    Args:
        rules: 当前Shell保存的规则前缀，按文件里的顺序。

    Returns:
        多行文字；没有规则时说明没有保存任何规则。
    """
    builtin = "内置的只读命令（如列目录、查看工作区内的文件、git status）不询问，这一项不能撤销。"
    if not rules:
        return f"这个工作区没有保存“以后不再询问”的命令规则。\n{builtin}"
    lines = [f"这个工作区保存了 {len(rules)} 条“以后不再询问”的命令规则："]
    lines += [f"  {number}. {rule_label(prefix)}" for number, prefix in enumerate(rules, start=1)]
    lines += ["撤销某一条：harnessix code approvals --remove 序号", builtin]
    return "\n".join(lines)
