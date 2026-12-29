"""`harnessix state` 命令：停机备份、验真、恢复，以及处理中断的恢复。"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.product_config.cli_json import print_json
from harnessix.product_state.backup import BackupManifest, Deadline, backup_state, verify_backup
from harnessix.product_state.restore import recover_restore, restore_state

# 默认时限，单位是秒。
_TIMEOUT_S = 120.0


def state_main(argv: Sequence[str] | None = None) -> None:
    """运行命令：成功时把 JSON 摘要写到标准输出，失败时把错误写到标准错误并以 2 退出。

    Args:
        argv: 不含程序名的参数；None 表示使用命令行的参数。

    Raises:
        SystemExit: 参数无效，或操作失败。
    """
    arguments = _parser().parse_args(argv)
    try:
        print_json(_execute(arguments), sort_keys=True)
    except KernelError as error:
        print_json({"code": error.code, "message": error.message}, file=sys.stderr)
    except OSError as error:
        message = f"不能读写文件: {error.strerror or type(error).__name__}"
        print_json({"code": "product_state_io_failed", "message": message}, file=sys.stderr)
    else:
        return
    raise SystemExit(2)


def _parser() -> argparse.ArgumentParser:
    """定义命令的参数。

    Returns:
        解析器。
    """
    parser = argparse.ArgumentParser(
        prog="harnessix state", description="产品状态停机备份、验真与恢复"
    )
    commands = parser.add_subparsers(dest="operation", required=True)
    backup = commands.add_parser("backup", help="创建完整可信备份")
    verify = commands.add_parser("verify", help="验证原本机备份")
    restore = commands.add_parser("restore", help="明确替换完整产品状态并保留原目录")
    recover = commands.add_parser("recover", help="明确完成或回退原未决恢复")
    for command in (backup, verify, restore, recover):
        command.add_argument("--state-directory", required=True, type=Path)
        command.add_argument("--timeout", type=float, default=_TIMEOUT_S)
    for command in (backup, verify, restore):
        command.add_argument("--backup-directory", required=True, type=Path)
    restore.add_argument("--restore-id", required=True, type=UUID)
    restore.add_argument("--confirm-backup", required=True, type=UUID)
    recover.add_argument("--confirm-restore", required=True, type=UUID)
    recover.add_argument("--mode", choices=("complete", "rollback"), required=True)
    return parser


def _execute(arguments: argparse.Namespace) -> dict[str, object]:
    """执行一个子命令。

    Args:
        arguments: 参数。

    Returns:
        不含路径与文件清单的摘要。

    Raises:
        KernelError: 操作失败。
        OSError: 不能读写文件。
    """
    state, deadline = arguments.state_directory, Deadline(arguments.timeout)
    if arguments.operation == "restore":
        return restore_state(
            state,
            arguments.backup_directory,
            restore_id=arguments.restore_id,
            confirmed=arguments.confirm_backup,
            deadline=deadline,
        ).model_dump(mode="json")
    if arguments.operation == "recover":
        return recover_restore(
            state, confirmed=arguments.confirm_restore, direction=arguments.mode
        ).model_dump(mode="json")
    if arguments.operation == "backup":
        return _summary("backed_up", backup_state(state, arguments.backup_directory, deadline))
    return _summary("verified", verify_backup(state, arguments.backup_directory, deadline))


def _summary(status: str, manifest: BackupManifest) -> dict[str, object]:
    """得出备份的摘要。

    Args:
        status: 做了什么。
        manifest: 清单。

    Returns:
        状态、编号、文件数与字节数。
    """
    return {
        "status": status,
        "backup_id": str(manifest.backup_id),
        "files": len(manifest.contents.files),
        "size_bytes": manifest.contents.size_bytes,
    }
