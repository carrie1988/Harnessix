"""解析Harnessix Code顶层命令并分派产品、模型验收和配置子命令。"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from importlib.metadata import PackageNotFoundError, version

from harnessix.licensing import render_license_notice


def _installed_version() -> str:
    """已安装包的版本号；没有包元数据（直接从源码目录运行）时返回一句说明。

    Returns:
        包元数据里的版本号；找不到`harnessix`包元数据时为“未知（未以包形式安装）”。
    """
    try:
        return version("harnessix")
    except PackageNotFoundError:
        return "未知（未以包形式安装）"


def _parser() -> argparse.ArgumentParser:
    """顶层解析器：负责`--version`、`--help`、未知命令的报错和`license`子命令。

    其余子命令在解析之前已由`_delegate_special_command`交给各自的入口；这里登记它们，
    只是为了让它们出现在帮助里。

    Returns:
        新建的解析器；子命令为必填，没有子命令时`parse_args`以退出码 2 结束。
    """
    parser = argparse.ArgumentParser(description="Harnessix Code")
    # 用户习惯先试`--version`；此前它报“缺少子命令”（2026-11-10 macOS实测）。
    parser.add_argument(
        "-V", "--version", action="version", version=f"harnessix {_installed_version()}"
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("model-smoke", help="运行显式启用的固定场景模型验收")
    subcommands.add_parser("agent", help="通过stdio App Server运行薄Agent CLI")
    subcommands.add_parser("code", help="启动全屏Coding Agent终端产品")
    subcommands.add_parser("exec", help="无头运行一个Coding Agent任务并输出JSON摘要")
    subcommands.add_parser("agent-server", help="按产品配置运行stdio App Server")
    subcommands.add_parser("config", help="诊断或迁移产品配置")
    subcommands.add_parser("state", help="停机备份并验证完整产品状态")
    subcommands.add_parser("data", help="列出、导出或删除本机会话数据，生成诊断信息")
    subcommands.add_parser("skills", help="查看 Agent 可用的 Skill 及未被采用的原因")
    subcommands.add_parser("mcp", help="查看并信任本机 MCP Server")
    subcommands.add_parser("license", help="显示社区许可证、源代码和商业许可信息")
    return parser


def _delegate_special_command(args: list[str]) -> bool:
    """按第一个参数把命令行交给对应子命令的入口；交出去了就返回True。

    每个子命令的模块在被选中时才导入，所以`--help`和其他子命令不会加载它的依赖。

    Args:
        args: 不含程序名的参数列表；只看第一个元素，其余原样交给子命令入口。

    Returns:
        第一个参数是`model-smoke`、`agent`、`agent-server`、`code`、`data`、`skills`、`mcp`、
        `exec`、`config`或`state`之一、且对应入口正常返回时为True；参数为空或是其他值（包括
        `license`、`--help`、`--version`）时为False，由顶层解析器处理。

    Raises:
        SystemExit: 子命令入口以退出码结束时原样传出。
    """
    if not args:
        return False
    if args[0] == "model-smoke":
        from harnessix.smoke.cli import main as smoke_main

        smoke_main(args[1:])
        return True
    if args[0] == "agent":
        from harnessix.agent_cli import main as agent_main

        agent_main(args[1:])
        return True
    if args[0] == "agent-server":
        from harnessix.product_config.cli import agent_server_main

        agent_server_main(args[1:])
        return True
    if args[0] == "code":
        from harnessix.product_ui.cli import code_main

        code_main(args[1:])
        return True
    if args[0] == "data":
        from harnessix.product_ui.data_cli import data_main

        data_main(args[1:])
        return True
    if args[0] == "skills":
        from harnessix.product_ui.skills_cli import skills_main

        skills_main(args[1:])
        return True
    if args[0] == "mcp":
        from harnessix.product_ui.mcp_cli import mcp_main

        mcp_main(args[1:])
        return True
    if args[0] == "exec":
        from harnessix.exec_cli import exec_main

        exec_main(args[1:])
        return True
    if args[0] == "config":
        from harnessix.product_config.cli import config_main

        config_main(args[1:])
        return True
    if args[0] == "state":
        from harnessix.product_config.state_backup.cli import state_main

        state_main(args[1:])
        return True
    return False


def _use_utf8_output() -> None:
    """标准输出与错误统一按UTF-8编码，保留各自原有的错误处理方式。

    Windows把重定向到管道或文件的输出按旧代码页（如cp1252）编码，中文帮助和提示会抛
    UnicodeEncodeError使命令崩溃；交互控制台本来就是UTF-8，不受影响。
    """

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors=getattr(stream, "errors", None))
            except (OSError, ValueError):
                # 已关闭或不可重配的宿主流保留原行为。
                pass


def main(argv: Sequence[str] | None = None) -> None:
    """`harnessix`命令的入口：统一输出编码，再把子命令分派给各自的实现。

    Args:
        argv: 不含程序名的参数列表；缺省取`sys.argv[1:]`。

    Raises:
        SystemExit: 参数无效，或子命令以退出码结束。
    """
    _use_utf8_output()
    args = list(sys.argv[1:] if argv is None else argv)
    if _delegate_special_command(args):
        return
    arguments = _parser().parse_args(args)
    if arguments.command == "license":
        print(render_license_notice())
        return
