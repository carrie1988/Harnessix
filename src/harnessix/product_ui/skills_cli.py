"""`harnessix skills list`：命令行入口，清单内容由产品配置层生成。"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from harnessix.product_actions.skill_diagnostics import list_product_skills


def _parser() -> argparse.ArgumentParser:
    """构造`harnessix skills`的参数解析器：子命令`list [工作区]`，工作区默认当前目录。

    Returns:
        新的解析器。
    """
    parser = argparse.ArgumentParser(prog="harnessix skills", description="查看可用的 Skill")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="列出 Agent 启动时可用的 Skill")
    listing.add_argument("workspace", nargs="?", type=Path, default=Path.cwd())
    return parser


def skills_main(argv: Sequence[str] | None = None) -> None:
    """`harnessix skills list`的入口：逐行打印Agent在该工作区启动时可用的Skill。

    清单与Agent启动时使用相同的来源和解析规则，不读写状态库。

    Args:
        argv: 子命令及其参数；省略时取`sys.argv[1:]`。
    """
    arguments = _parser().parse_args(argv)
    print("\n".join(list_product_skills(arguments.workspace)))
