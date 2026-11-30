"""产品配置：解析用户命令并调用对应应用服务，不承载领域规则。"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from typing import TextIO

from harnessix.domain.errors import KernelError
from harnessix.product_config.cli_json import print_json
from harnessix.product_config.codec import load_product_config
from harnessix.product_config.contracts import ProductConfigSnapshot
from harnessix.product_config.migration import migrate_product_config_file
from harnessix.product_config.runtime import (
    diagnose_configuration,
    environment_secret_provider,
    select_profile,
)
from harnessix.product_config.server import run_product_stdio
from harnessix.product_config.store import SQLiteProductConfigStore


def _config_parser() -> argparse.ArgumentParser:
    """构造`harnessix config`的参数解析器。

    子命令`diagnose`：`--config`配置文件（必填）、`--profile`要诊断的Profile（默认活动Profile）、
    `--state-database`保存快照的状态库（可选）。子命令`migrate`：`--config`（必填）、
    `--expected-source-sha256`调用方读到的配置文件SHA-256（必填）、`--state-database`（可选）。

    Returns:
        参数解析器。
    """
    parser = argparse.ArgumentParser(prog="harnessix config", description="产品配置管理")
    commands = parser.add_subparsers(dest="operation", required=True)
    diagnose = commands.add_parser("diagnose", help="离线诊断Provider/Profile/Secret")
    diagnose.add_argument("--config", required=True)
    diagnose.add_argument("--profile")
    diagnose.add_argument("--state-database")
    migrate = commands.add_parser("migrate", help="以源摘要CAS迁移v1配置")
    migrate.add_argument("--config", required=True)
    migrate.add_argument("--expected-source-sha256", required=True)
    migrate.add_argument("--state-database")
    return parser


def _server_parser() -> argparse.ArgumentParser:
    """构造`harnessix agent-server`的参数解析器。

    必填`--config`、`--workspace`、`--state-directory`；可选`--action-config`、`--profile`、
    三个`--expected-active-*`（要求当前活动配置、Profile、Action配置与调用方看到的一致）、
    `--git-executable`，以及两个开关（含义见下方注释）。各参数原样传给`run_product_stdio`。

    Returns:
        参数解析器。
    """
    parser = argparse.ArgumentParser(
        prog="harnessix agent-server", description="运行已配置的stdio Agent Server"
    )
    parser.add_argument("--config", required=True)
    parser.add_argument("--action-config")
    parser.add_argument("--profile")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--state-directory", required=True)
    parser.add_argument("--expected-active-sha256")
    parser.add_argument("--expected-active-profile")
    parser.add_argument("--expected-active-action-sha256")
    parser.add_argument("--git-executable")
    # 仅由用户入口在未指定Action配置时传入（ADR 0111第2.2节）。
    parser.add_argument("--zero-config-actions", action="store_true")
    # 仅由无人值守入口（harnessix exec与评测协议运行器）传入：开启完成守卫与Turn开头的上限说明，
    # 费用未知时按预留额继续。
    parser.add_argument("--unattended", action="store_true")
    return parser


def _print(value: object, *, file: TextIO | None = None) -> None:
    """把结果打印成一行JSON（键排序，不允许NaN）；pydantic对象先转成JSON形式。

    Args:
        value: 要打印的值；有`model_dump`方法时按`mode="json"`转换。
        file: 输出流；None表示标准输出。
    """
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    print_json(value, file=file, sort_keys=True, allow_nan=False)


def _exit_with_error(code: str, message: str, *, retryable: bool = False) -> None:
    """把错误以一行JSON写到标准错误，并以退出码2结束进程。

    Args:
        code: 错误码。
        message: 错误消息。
        retryable: 调用方能否原样重试。

    Raises:
        SystemExit: 总是抛出，退出码为 2。
    """
    _print({"code": code, "message": message, "retryable": retryable}, file=sys.stderr)
    raise SystemExit(2) from None


def config_main(argv: Sequence[str] | None = None) -> None:
    """`harnessix config`的入口：`diagnose`离线诊断配置，`migrate`把v1配置文件迁移到v2。

    结果以一行JSON写到标准输出。`diagnose`在报告就绪时以退出码0结束，未就绪时为2；
    `migrate`成功时正常返回。给出`--state-database`时，`diagnose`把配置快照存入该状态库，
    `migrate`把迁移记入它的审计链。失败时以`{"code", "message", "retryable"}`写到标准错误，
    退出码2；非`KernelError`的异常统一报为`product_internal_failure`，不输出异常原文。

    Args:
        argv: 命令行参数（不含`harnessix config`本身）；None表示取进程参数。
    """
    args = _config_parser().parse_args(argv)
    try:
        if args.operation == "diagnose":
            # 认出v1才能报“需要迁移”；只认v2时v1被报成笼统的product_config_invalid。
            loaded = load_product_config(args.config, allow_legacy=True)
            if not isinstance(loaded, ProductConfigSnapshot):
                raise KernelError("product_config_migration_required", "产品配置必须迁移到v2")
            selection = select_profile(loaded, args.profile)
            report = diagnose_configuration(
                loaded,
                selection,
                environment_secret_provider(loaded.config),
            )
            if args.state_database:
                with SQLiteProductConfigStore(args.state_database) as store:
                    store.save_snapshot(loaded)
            _print(report)
            raise SystemExit(0 if report.ready else 2)
        receipt = migrate_product_config_file(
            args.config,
            expected_source_sha256=args.expected_source_sha256,
        )
        if args.state_database:
            loaded = load_product_config(args.config)
            assert isinstance(loaded, ProductConfigSnapshot)
            with SQLiteProductConfigStore(args.state_database) as store:
                store.record_migration(receipt, loaded)
        _print(receipt)
    except KernelError as error:
        _exit_with_error(error.code, error.message, retryable=error.retryable)
    except Exception:
        _exit_with_error("product_internal_failure", "产品配置操作发生内部错误")


def agent_server_main(argv: Sequence[str] | None = None) -> None:
    """`harnessix agent-server`的入口：在标准输入输出上运行已配置的Agent Server，直到服务结束。

    协议消息走标准输入输出的二进制流；启动或运行失败时把错误以一行JSON写到标准错误，
    退出码2。

    Args:
        argv: 命令行参数（不含`harnessix agent-server`本身）；None表示取进程参数。
    """
    args = _server_parser().parse_args(argv)
    try:
        asyncio.run(
            run_product_stdio(
                config_path=args.config,
                action_config_path=args.action_config,
                profile_id=args.profile,
                workspace=args.workspace,
                state_directory=args.state_directory,
                input_stream=sys.stdin.buffer,
                output_stream=sys.stdout.buffer,
                expected_active_sha256=args.expected_active_sha256,
                expected_active_profile=args.expected_active_profile,
                expected_active_action_sha256=args.expected_active_action_sha256,
                git_executable=args.git_executable,
                zero_config_actions=args.zero_config_actions,
                unattended=args.unattended,
            )
        )
    except KernelError as error:
        _exit_with_error(error.code, error.message, retryable=error.retryable)
    except Exception:
        _exit_with_error("product_internal_failure", "产品运行时发生内部错误")
