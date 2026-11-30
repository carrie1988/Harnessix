"""正式停机备份、验真、完整恢复及显式结算；只输出低敏摘要和固定错误。"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.product_config.cli_json import print_json
from harnessix.product_config.state_backup.operations import (
    backup_product_state,
    verify_product_backup,
)
from harnessix.product_config.state_restore.operations import (
    recover_product_state_restore,
    restore_product_state,
)


def state_main(argv: Sequence[str] | None = None) -> None:
    """运行`harnessix state`命令：单一产品的离线状态入口，不提供清理、跨机迁移或未知历史重签。

    子命令：`backup`创建完整可信备份，`verify`验证本机备份，`restore`用备份替换完整产品状态并
    保留原目录，`recover`完成或回退一次未决的恢复。每个子命令都有`--timeout`（秒，默认 120）。

    流程：解析参数，运行对应操作，成功时把结果以JSON（键排序）打印到标准输出；`KernelError`
    时把错误码与消息以JSON打印到标准错误并以退出码 2 结束；其他异常同样以退出码 2 结束，错误码
    为`product_backup_internal_failure`（备份、验真）或`product_restore_internal_failure`
    （恢复、结算），不输出异常原文。

    Args:
        argv: 命令行参数（不含程序名）；None表示使用`sys.argv`。

    Raises:
        SystemExit: 参数无效时由`argparse`抛出；操作失败时退出码为 2。
    """
    parser = argparse.ArgumentParser(
        prog="harnessix state", description="产品状态停机备份、验真与恢复"
    )
    commands = parser.add_subparsers(dest="operation", required=True)
    for operation, help_text in (("backup", "创建完整可信备份"), ("verify", "验证原本机备份")):
        command = commands.add_parser(operation, help=help_text)
        command.add_argument("--state-directory", required=True, type=Path)
        command.add_argument("--backup-directory", required=True, type=Path)
        command.add_argument("--timeout", type=float, default=120.0)
    restore = commands.add_parser("restore", help="明确替换完整产品状态并保留原目录")
    restore.add_argument("--state-directory", required=True, type=Path)
    restore.add_argument("--backup-directory", required=True, type=Path)
    restore.add_argument("--restore-id", required=True, type=_uuid)
    restore.add_argument("--confirm-backup", required=True, type=_uuid)
    restore.add_argument("--timeout", type=float, default=120.0)
    recover = commands.add_parser("recover", help="明确完成或回退原未决恢复")
    recover.add_argument("--state-directory", required=True, type=Path)
    recover.add_argument("--confirm-restore", required=True, type=_uuid)
    recover.add_argument("--mode", choices=("complete", "rollback"), required=True)
    recover.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args(argv)
    try:
        print_json(asyncio.run(_execute(args)), sort_keys=True)
    except KernelError as error:
        print_json({"code": error.code, "message": error.message}, file=sys.stderr)
        raise SystemExit(2) from None
    except Exception:
        code = (
            "product_backup_internal_failure"
            if args.operation in {"backup", "verify"}
            else "product_restore_internal_failure"
        )
        print_json({"code": code, "message": "产品状态操作失败"}, file=sys.stderr)
        raise SystemExit(2) from None


def _uuid(value: str) -> UUID:
    """把命令行参数解析成UUID，供`argparse`的`type`使用。

    Args:
        value: 命令行上的文本。

    Returns:
        解析出的UUID。

    Raises:
        argparse.ArgumentTypeError: 文本不是UUID；`argparse`据此报告参数错误。
    """
    try:
        return UUID(value)
    except ValueError:
        raise argparse.ArgumentTypeError("恢复身份必须是UUID") from None


async def _execute(args: argparse.Namespace) -> dict[str, object]:
    """按子命令调用对应的操作，返回要输出的低敏摘要（不含路径与文件清单）。

    Args:
        args: 已解析的命令行参数，`operation`是子命令名。

    Returns:
        `restore`与`recover`为操作结果合同的JSON形式；`backup`与`verify`为四个键：`status`
        （`backed_up`或`verified`）、`backup_id`、`files`（文件个数）、`size_bytes`（合计字节数）。

    Raises:
        KernelError: 操作抛出的错误，原样向上传出。
    """
    if args.operation == "restore":
        result = await restore_product_state(
            args.state_directory,
            args.backup_directory,
            restore_id=args.restore_id,
            confirm_backup_id=args.confirm_backup,
            budget_seconds=args.timeout,
        )
        return result.model_dump(mode="json")
    if args.operation == "recover":
        result = await recover_product_state_restore(
            args.state_directory,
            confirm_restore_id=args.confirm_restore,
            mode=args.mode,
            budget_seconds=args.timeout,
        )
        return result.model_dump(mode="json")
    handler = backup_product_state if args.operation == "backup" else verify_product_backup
    manifest = await handler(
        args.state_directory, args.backup_directory, budget_seconds=args.timeout
    )
    return {
        "status": "backed_up" if args.operation == "backup" else "verified",
        "backup_id": str(manifest.backup_id),
        "files": len(manifest.files),
        "size_bytes": sum(entry.size_bytes for entry in manifest.files),
    }
