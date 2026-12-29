"""`harnessix config` 与 `harnessix agent-server` 命令。"""

import argparse
import asyncio
import os
import signal
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import NoReturn

from agentweft.adapters.observability import configure_export

from harnessix.app_server.server import product_version
from harnessix.domain.errors import KernelError
from harnessix.host.postgres import run_host
from harnessix.host.store import Activation
from harnessix.product_config.cli_json import print_json
from harnessix.product_config.codec import load_product_config
from harnessix.product_config.contracts import ProductConfigSnapshot
from harnessix.product_runtime.diagnosis import diagnose_configuration, select_profile
from harnessix.product_runtime.preflight import ProductPreflightRequest
from harnessix.product_runtime.server import run_product_stdio

# `config diagnose --state-database` 用来保存配置快照的表。
_SNAPSHOTS = """
CREATE TABLE IF NOT EXISTS product_config_snapshots (
    config_sha256 TEXT PRIMARY KEY, source_sha256 TEXT NOT NULL, payload TEXT NOT NULL
) STRICT
"""


def config_main(argv: Sequence[str] | None = None) -> None:
    """离线检查产品配置，把结果写到标准输出；配置可以使用时退出码为 0，否则为 2。

    Args:
        argv: 命令行参数；None 表示当前进程的。
    """
    parser = argparse.ArgumentParser(prog="harnessix config", description="产品配置管理")
    commands = parser.add_subparsers(dest="operation", required=True)
    diagnose = commands.add_parser("diagnose", help="离线诊断Provider/Profile/Secret")
    diagnose.add_argument("--config", required=True)
    diagnose.add_argument("--profile")
    diagnose.add_argument("--state-database", type=Path)
    args = parser.parse_args(argv)
    try:
        snapshot = load_product_config(args.config)
        report = diagnose_configuration(snapshot, select_profile(snapshot, args.profile))
        if args.state_database:
            _save_snapshot(args.state_database, snapshot)
    except KernelError as error:
        _exit_with_error(error)
    except Exception:  # noqa: BLE001 异常内容可能含有配置，不能输出
        _exit_with_error(KernelError("product_internal_failure", "产品配置操作发生内部错误"))
    print_json(report.model_dump(mode="json"), sort_keys=True, allow_nan=False)
    raise SystemExit(0 if report.ready else 2)


def agent_server_main(argv: Sequence[str] | None = None) -> None:
    """通过标准输入输出提供服务，直到输入结束。

    Args:
        argv: 命令行参数；None 表示当前进程的。
    """
    parser = argparse.ArgumentParser(
        prog="harnessix agent-server", description="运行已配置的stdio Agent Server"
    )
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--action-config", type=Path)
    parser.add_argument("--profile")
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--state-directory", required=True, type=Path)
    parser.add_argument("--expected-active-sha256")
    parser.add_argument("--expected-active-profile")
    parser.add_argument("--expected-active-action-sha256")
    parser.add_argument("--git-executable", type=Path)
    parser.add_argument("--zero-config-actions", action="store_true")
    parser.add_argument("--unattended", action="store_true")
    args = parser.parse_args(argv)
    try:
        run_host(_serve(args))
    except asyncio.CancelledError:
        # 收到终止信号后已经停止各项服务，再按信号的默认方式退出，退出状态才正确。
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)
    except KernelError as error:
        _exit_with_error(error)
    except Exception:  # noqa: BLE001 异常内容可能含有配置，不能输出
        _exit_with_error(KernelError("product_internal_failure", "产品运行时发生内部错误"))


async def _serve(args: argparse.Namespace) -> None:
    """运行服务，收到终止信号时先停止数据库与 MCP 服务再退出。

    配置了 OpenTelemetry 的接收地址时发送链路与指标，其中没有对话与代码。

    Args:
        args: 命令行参数。
    """
    task = asyncio.current_task()
    if task and os.name != "nt":
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    finish_export = configure_export("harnessix", product_version())
    try:
        await run_product_stdio(
            _request(args),
            sys.stdin.buffer,
            sys.stdout.buffer,
            expected=Activation(
                args.expected_active_sha256,
                args.expected_active_profile,
                args.expected_active_action_sha256,
            ),
            unattended=args.unattended,
        )
    finally:
        await asyncio.to_thread(finish_export)


def _request(args: argparse.Namespace) -> ProductPreflightRequest:
    """从命令行参数取得使用的配置、工作区与状态目录。

    Args:
        args: 命令行参数。

    Returns:
        预检参数。
    """
    actions = args.action_config
    return ProductPreflightRequest(
        mode="startup",
        config_path=args.config.absolute(),
        action_config_path=actions.absolute() if actions else None,
        profile_id=args.profile,
        workspace=args.workspace.absolute(),
        state_directory=args.state_directory.absolute(),
        git_executable=args.git_executable,
        require_tui=False,
        zero_config_actions=args.zero_config_actions and actions is None,
    )


def _save_snapshot(path: Path, snapshot: ProductConfigSnapshot) -> None:
    """把配置保存到 SQLite 数据库，供日后核对。配置中只有密钥的名称，没有内容。

    Args:
        path: 数据库文件，不存在时创建，只有当前用户能读写。
        snapshot: 产品配置。
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.touch(mode=0o600)
    row = (snapshot.config_sha256, snapshot.source_sha256, snapshot.model_dump_json())
    with closing(sqlite3.connect(path)) as database, database:
        database.execute(_SNAPSHOTS)
        database.execute("INSERT OR IGNORE INTO product_config_snapshots VALUES (?, ?, ?)", row)


def _exit_with_error(error: KernelError) -> NoReturn:
    """把错误写到标准错误并退出，退出码为 2。

    Args:
        error: 错误。
    """
    content = {"code": error.code, "message": error.message, "retryable": error.retryable}
    print_json(content, file=sys.stderr, sort_keys=True, allow_nan=False)
    raise SystemExit(2)
