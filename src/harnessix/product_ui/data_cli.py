"""用户数据管理：列出、导出和删除本机会话数据，生成不含正文的诊断信息。

删除必须输入目录指纹确认，并持有状态锁，运行中的工作区会被拒绝。
卸载产品不会调用这里的逻辑，用户数据只有在这里才会被删除。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import shutil
from collections.abc import Awaitable, Iterable, Sequence
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from harnessix.domain.errors import KernelError
from harnessix.product_config.cli_json import print_json
from harnessix.product_config.preflight.runner import run_product_preflight
from harnessix.product_config.state_owner.owner import product_state_owner, state_owner_anchor
from harnessix.product_ui.cli import (
    _default_config,
    _default_state_directory,
    _preflight_request,
    _server_command,
    _workspace,
)
from harnessix.product_ui.contracts import workspace_identity_fingerprint
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.git_detection import detected_git_executable
from harnessix.protocol.contracts import EventsReplayResult, ThreadView
from harnessix.sdk import AgentClient, AgentSDKError, SubprocessAgentTransport
from harnessix.sdk.event_pages import read_event_page

# 导出时每页事件的起始条数；被服务端以超限拒绝时逐次减半。
_REPLAY_PAGE = 256
WORKSPACE_BUSY = (
    "这个工作区的会话正被另一个 Harnessix 使用（例如仍打开着的 harnessix code）。"
    "请先在那里按 Ctrl+Q 退出，再重新运行这个命令"
)


def workspaces_root() -> Path:
    """各工作区状态目录的默认根目录：`~/.harnessix/workspaces`。

    `list`与`delete`只看这个目录，不包括用`--state-directory`或环境变量另行指定的状态目录。
    """
    return Path.home() / ".harnessix" / "workspaces"


def _directory_size(path: Path) -> int:
    """目录下全部文件的字节数之和；读不到的文件跳过，不跟随符号链接。"""
    total = 0
    for directory, _, names in os.walk(path):
        for name in names:
            try:
                total += os.lstat(Path(directory) / name).st_size
            except OSError:
                continue
    return total


def list_workspaces(root: Path) -> list[dict[str, object]]:
    """每个工作区状态目录的指纹、大小和最近修改时间，不读取会话内容。"""

    if not root.is_dir():
        return []
    return [
        {
            "fingerprint": entry.name,
            "size_bytes": _directory_size(entry),
            "modified": int(entry.stat().st_mtime),
        }
        for entry in sorted(root.iterdir())
        if entry.is_dir() and not entry.is_symlink()
    ]


def is_state_directory(path: Path) -> bool:
    """用户给出的目录确是产品状态目录：有runtime且产品取过状态锁。填错成项目目录时不列出、不删除。"""

    runtime = path / "runtime"
    return (
        path.is_dir()
        and not path.is_symlink()
        and runtime.is_dir()
        and state_owner_anchor(runtime).is_dir()
    )


def given_state_directory(arguments: argparse.Namespace) -> Path | None:
    """按`harnessix code`的规则给出的状态目录：--state-directory优先，其次环境变量。"""

    if getattr(arguments, "state_directory", None):
        return Path(arguments.state_directory).absolute()
    configured = os.getenv("HARNESSIX_PRODUCT_STATE_DIRECTORY")
    return Path(configured).absolute() if configured else None


def _list(root: Path, given: Path | None) -> list[dict[str, object]]:
    entries = list_workspaces(root)
    if given is not None and given.parent != root and is_state_directory(given):
        entries.append(
            {
                "fingerprint": given.name,
                "size_bytes": _directory_size(given),
                "modified": int(given.stat().st_mtime),
                "state_directory": str(given),
            }
        )
    return entries


def _delete(root: Path, arguments: argparse.Namespace) -> str:
    """按`harnessix code`的规则找状态目录：--state-directory优先，其次环境变量（--fingerprint时不看
    环境变量，它只指默认目录下的目录），否则是默认目录下该工作区的指纹目录。确认口令都是目录名。
    """

    use_given = arguments.state_directory or not arguments.fingerprint
    given = given_state_directory(arguments) if use_given else None
    if given is None:
        fingerprint = arguments.fingerprint or workspace_identity_fingerprint(
            str(Path(arguments.workspace).resolve())
        )
        delete_workspace_state(root, fingerprint, confirm=arguments.confirm)
        return str(fingerprint)
    if given.parent != root and not is_state_directory(given):
        raise ProductUIError("data_workspace_missing", "没有找到该工作区的数据")
    delete_workspace_state(given.parent, given.name, confirm=arguments.confirm)
    return given.name


def delete_workspace_state(root: Path, fingerprint: str, *, confirm: str) -> None:
    """确认指纹一致且工作区没有运行中的宿主时，删除该工作区的全部会话数据。"""

    if confirm != fingerprint:
        raise ProductUIError("data_delete_unconfirmed", f"确认删除请加上 --confirm {fingerprint}")
    target = root / fingerprint
    if Path(fingerprint).name != fingerprint or target.is_symlink() or not target.is_dir():
        raise ProductUIError("data_workspace_missing", "没有找到该工作区的数据")
    runtime = target / "runtime"
    try:
        if not runtime.is_dir():
            shutil.rmtree(target)
            return
        # 持锁期间删除锁目录以外的全部数据；Windows不能删除仍被打开的锁文件和被固定的目录，
        # 释放锁后再删除锁目录与工作区目录本身（2026-11-11 Windows实机：此前一律删除失败）。
        anchor = state_owner_anchor(runtime).name
        with product_state_owner(runtime):
            for entry in target.iterdir():
                if entry.name != anchor:
                    _remove(entry)
        shutil.rmtree(target)
    except KernelError as error:
        if error.code == "product_state_busy":
            raise ProductUIError("data_workspace_busy", WORKSPACE_BUSY) from None
        raise ProductUIError("data_delete_failed", "无法锁定该工作区的状态") from None
    except OSError:
        raise ProductUIError("data_delete_failed", "删除数据时发生文件错误") from None


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def thread_diagnostics(thread: ThreadView) -> dict[str, object]:
    """只保留状态、错误码和用量；不含路径、提示词、模型输出或工具内容。"""

    turn = thread.latest_turn
    return {
        "thread_id": str(thread.thread_id),
        "turn_count": thread.turn_count,
        "archived": thread.archive is not None,
        "latest_turn": None
        if turn is None
        else {
            "status": turn.status,
            "error_code": None if turn.error is None else turn.error.code,
            "model_steps": turn.model_steps,
            "input_tokens": turn.usage.input_tokens,
            "output_tokens": turn.usage.output_tokens,
        },
    }


async def _all_threads(client: AgentClient) -> list[ThreadView]:
    """读出工作区的全部Thread：先未归档，再已归档。"""
    threads: list[ThreadView] = []
    for archived in (False, True):
        cursor: str | None = None
        while True:
            page = await client.list_threads(cursor=cursor, limit=200, archived=archived)
            threads.extend(page.threads)
            cursor = page.next_cursor
            if cursor is None:
                break
    return threads


async def _thread_events(client: AgentClient, thread: ThreadView) -> list[dict[str, Any]]:
    """逐页读出全部事件；服务端以超限拒绝一页时减半页长重读，此后沿用缩小的页长。

    每页都经公开结果保护扫描（字节与工作量有上限），工具输出大的会话256个事件一页放不下，
    此前导出以public_output_limit失败（Beta Issue #43）。终端界面一直按这个办法读历史。
    """
    events: list[dict[str, Any]] = []
    cursor, limit = 0, _REPLAY_PAGE
    while True:

        def fetch(size: int, after: int = cursor) -> Awaitable[EventsReplayResult]:
            return client.replay_events(thread.thread_id, after_cursor=after, limit=size)

        page, limit = await read_event_page(fetch, limit)
        events.extend(event.model_dump(mode="json", by_alias=True) for event in page.events)
        if not page.has_more or page.scanned_through <= cursor:
            return events
        cursor = page.scanned_through


def _write_private_json(path: Path, value: object) -> None:
    """只创建新文件，权限仅当前用户可读写，避免覆盖已有文件。"""

    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def _state_directory(workspace: Path, arguments: argparse.Namespace) -> Path:
    """与`harnessix code`同一规则：--state-directory优先，否则按环境变量或工作区默认目录。"""

    if arguments.state_directory:
        return Path(arguments.state_directory).absolute()
    return _default_state_directory(workspace)


def _client(workspace: Path, arguments: argparse.Namespace) -> AgentClient:
    """按与`harnessix code`相同的规则拼出Agent Server命令，返回尚未握手的客户端。"""
    # 必须与产品运行时使用同样的启动参数，否则状态目录会因配置变化拒绝打开。
    config = Path(arguments.config).absolute() if arguments.config else _default_config()
    command = _server_command(
        config=config,
        action_config=None,
        profile=arguments.profile,
        workspace=workspace,
        runtime_state=_state_directory(workspace, arguments) / "runtime",
        git_executable=detected_git_executable(None, workspace),
    )
    return AgentClient(SubprocessAgentTransport(command), client_name="harnessix-data")


def _ensure_not_in_use(runtime: Path) -> None:
    """会话由正在运行的宿主独占（如仍打开着的harnessix code）；此时读取会话的服务端启动即退出。

    此前导出只报server_closed并建议运行doctor，doctor却全部通过（Beta Issue #41）。
    """
    if not runtime.is_dir():
        return
    try:
        with product_state_owner(runtime):
            pass
    except KernelError as error:
        if error.code == "product_state_busy":
            raise ProductUIError("data_workspace_busy", WORKSPACE_BUSY) from None
        raise


async def _read_threads(
    workspace: Path, arguments: argparse.Namespace, *, with_events: bool
) -> list[dict[str, object]]:
    """启动一个Agent Server读出工作区的会话，用完即关闭。

    Args:
        with_events: 为True时返回每个Thread的快照与全部事件（导出用）；否则只返回诊断摘要。

    Raises:
        ProductUIError: `data_workspace_busy`——工作区正被另一个Harnessix进程使用。
        AgentSDKError: 服务端无法启动或读取失败。
    """
    _ensure_not_in_use(_state_directory(workspace, arguments) / "runtime")
    client = _client(workspace, arguments)
    try:
        await client.initialize()
        threads = await _all_threads(client)
        if not with_events:
            return [thread_diagnostics(item) for item in threads]
        return [
            {
                "thread": item.model_dump(mode="json", by_alias=True),
                "events": await _thread_events(client, item),
            }
            for item in threads
        ]
    finally:
        await client.close()


def _doctor(arguments: argparse.Namespace) -> dict[str, object]:
    """运行一次不要求终端界面的离线预检，返回报告的JSON形状。"""
    request = argparse.Namespace(
        workspace=arguments.workspace,
        config=arguments.config,
        action_config=None,
        profile=arguments.profile,
        state_directory=arguments.state_directory,
        git_executable=detected_git_executable(None, Path(arguments.workspace).absolute()),
    )
    report = run_product_preflight(_preflight_request(request, mode="doctor", require_tui=False))
    return report.model_dump(mode="json")


def _installed_version() -> str:
    try:
        return version("harnessix")
    except PackageNotFoundError:
        return "unknown"


def _diagnostics(arguments: argparse.Namespace) -> dict[str, object]:
    """诊断信息：版本、平台、预检报告与各会话的状态摘要；读不出会话时只记错误码，不中断。"""
    workspace = _workspace(arguments.workspace)
    result: dict[str, object] = {
        "spec_version": "harnessix.diagnostics/v1",
        "harnessix_version": _installed_version(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "doctor": _doctor(arguments),
    }
    try:
        result["threads"] = asyncio.run(_read_threads(workspace, arguments, with_events=False))
    except (AgentSDKError, ProductUIError) as error:
        result["threads_error"] = error.code
    return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="harnessix data", description="管理本机的会话数据")
    commands = parser.add_subparsers(dest="operation", required=True)
    listing = commands.add_parser("list", help="列出各工作区的数据目录")
    delete = commands.add_parser("delete", help="删除一个工作区的全部会话数据")
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("--workspace")
    target.add_argument("--fingerprint")
    delete.add_argument("--confirm", required=True, help="再次输入目录指纹以确认删除")
    for command in (listing, delete):
        command.add_argument(
            "--state-directory",
            help="启动 harnessix code 时用过 --state-directory 的话，这里填同一个目录",
        )
    for name, text in (("export", "导出完整会话"), ("diagnostics", "生成不含正文的诊断信息")):
        command = commands.add_parser(name, help=text)
        command.add_argument("workspace", nargs="?", default=".")
        command.add_argument("--output", required=True)
        command.add_argument("--config")
        command.add_argument("--profile")
        command.add_argument(
            "--state-directory",
            help="启动 harnessix code 时用过 --state-directory 的话，这里填同一个目录",
        )
    return parser


def _receipt(
    output: Path, threads: object, workspace: Path, arguments: argparse.Namespace
) -> dict[str, object]:
    """写明输出文件；一个会话也没读到时指出查的是哪个状态目录，空结果不等于没有问题。"""

    receipt: dict[str, object] = {"written": str(output)}
    if isinstance(threads, list) and not threads:
        receipt["threads"] = 0
        receipt["state_directory"] = str(_state_directory(workspace, arguments))
        receipt["note"] = (
            "这个状态目录里没有会话。启动 harnessix code 时如果用了 --state-directory，"
            "请加上同一个目录再运行一次"
        )
    return receipt


def _run(arguments: argparse.Namespace) -> Iterable[object]:
    """执行子命令并返回要打印的结果；`export`与`diagnostics`把内容写入新文件，只返回回执。"""
    root = workspaces_root()
    if arguments.operation == "list":
        return _list(root, given_state_directory(arguments))
    if arguments.operation == "delete":
        return [{"deleted": _delete(root, arguments)}]
    output = Path(arguments.output).absolute()
    workspace = _workspace(arguments.workspace)
    threads: object
    if arguments.operation == "export":
        threads = asyncio.run(_read_threads(workspace, arguments, with_events=True))
        _write_private_json(
            output, {"spec_version": "harnessix.data-export/v1", "threads": threads}
        )
    else:
        diagnostics = _diagnostics(arguments)
        threads = diagnostics.get("threads")
        _write_private_json(output, diagnostics)
    return [_receipt(output, threads, workspace, arguments)]


def data_main(argv: Sequence[str] | None = None) -> None:
    """`harnessix data`的入口：`list`、`delete`、`export`、`diagnostics`。

    成功时把结果以JSON打印到标准输出。`export`与`diagnostics`只创建新文件（仅当前用户可读写），
    不覆盖已有文件。

    Args:
        argv: 子命令及其参数；省略时取`sys.argv[1:]`。

    Raises:
        SystemExit: 退出码2——操作失败；此前已把`code`与`message`以JSON打印到标准输出。
    """
    arguments = _parser().parse_args(argv)
    try:
        result = _run(arguments)
    except ProductUIError as error:
        print_json({"code": error.code, "message": error.message})
        raise SystemExit(2) from None
    except FileExistsError:
        print_json({"code": "data_output_exists", "message": "输出文件已存在"})
        raise SystemExit(2) from None
    except AgentSDKError as error:
        print_json({"code": error.code, "message": "无法读取会话，请先运行 harnessix code doctor"})
        raise SystemExit(2) from None
    print_json(result, indent=2)
