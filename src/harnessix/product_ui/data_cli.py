"""用户数据管理：列出、导出和删除本机会话数据，生成不含正文的诊断信息。

删除必须输入目录指纹确认，并持有状态锁，运行中的工作区会被拒绝。删除不读取、不解析任何数据，所以
旧版本写下、当前版本读不了的数据也用它清理（ADR 0200）；导出要经服务端读取，只能导出当前格式的数据。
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
from harnessix.product_config.state_format.inspection import require_current_state_format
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

# 导出时每页事件的起始条数（单位：个）；被服务端以超限拒绝时逐次减半，此后沿用缩小的值。
_REPLAY_PAGE = 256
# 工作区的状态锁被另一个进程持有（错误码`data_workspace_busy`）时给用户的说明；导出、诊断与
# 删除共用。
WORKSPACE_BUSY = (
    "这个工作区的会话正被另一个 Harnessix 使用（例如仍打开着的 harnessix code）。"
    "请先在那里按 Ctrl+Q 退出，再重新运行这个命令"
)


def workspaces_root() -> Path:
    """各工作区状态目录的默认根目录：`~/.harnessix/workspaces`。

    `list`与`delete`只看这个目录，不包括用`--state-directory`或环境变量另行指定的状态目录。

    Returns:
        当前用户主目录下的`.harnessix/workspaces`；不检查它是否存在。
    """
    return Path.home() / ".harnessix" / "workspaces"


def _directory_size(path: Path) -> int:
    """统计目录下全部文件的字节数之和；读不到的文件跳过，不跟随符号链接。

    Args:
        path: 要统计的目录。

    Returns:
        各文件`lstat`大小之和，单位字节；目录为空或不存在时为0。
    """
    total = 0
    for directory, _, names in os.walk(path):
        for name in names:
            try:
                total += os.lstat(Path(directory) / name).st_size
            except OSError:
                continue
    return total


def list_workspaces(root: Path) -> list[dict[str, object]]:
    """列出每个工作区状态目录的指纹、大小和最近修改时间，不读取会话内容。

    Args:
        root: 状态目录的根，通常是`workspaces_root()`。

    Returns:
        按目录名排序，每项含`fingerprint`（目录名）、`size_bytes`（字节）与`modified`（Unix
        时间戳，秒）；符号链接与普通文件不列出；`root`不是目录时为空列表。
    """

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
    """判断用户给出的目录确是产品状态目录：有runtime且产品取过状态锁。

    这项检查防止把填错的项目目录当成状态目录整个列出或删除。

    Args:
        path: 用户经`--state-directory`或环境变量给出的目录。

    Returns:
        目录是真实目录（不是符号链接），且含`runtime`子目录和其中的状态锁目录时为True。
    """

    runtime = path / "runtime"
    return (
        path.is_dir()
        and not path.is_symlink()
        and runtime.is_dir()
        and state_owner_anchor(runtime).is_dir()
    )


def given_state_directory(arguments: argparse.Namespace) -> Path | None:
    """按`harnessix code`的规则给出的状态目录：--state-directory优先，其次环境变量。

    Args:
        arguments: 解析后的参数；没有`state_directory`属性的子命令视为没有给出。

    Returns:
        `--state-directory`或`HARNESSIX_PRODUCT_STATE_DIRECTORY`的绝对路径；都没有时为None。
    """

    if getattr(arguments, "state_directory", None):
        return Path(arguments.state_directory).absolute()
    configured = os.getenv("HARNESSIX_PRODUCT_STATE_DIRECTORY")
    return Path(configured).absolute() if configured else None


def _list(root: Path, given: Path | None) -> list[dict[str, object]]:
    """执行`data list`：列出默认根目录下的各项，再追加用户给出的状态目录。

    Args:
        root: 默认状态目录的根。
        given: 用户给出的状态目录；None表示没有给出。

    Returns:
        `list_workspaces`的各项；`given`不在`root`下且通过`is_state_directory`时，再追加一项
        并带`state_directory`（绝对路径）。
    """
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
    """执行`data delete`：按`harnessix code`的规则找到状态目录并删除。

    --state-directory优先，其次环境变量（--fingerprint时不看环境变量，它只指默认目录下的目录），
    否则是默认目录下该工作区的指纹目录。确认口令都是目录名。

    Args:
        root: 默认状态目录的根。
        arguments: 解析后的参数：`workspace`或`fingerprint`二选一、`confirm`、`state_directory`。

    Returns:
        被删除的目录名（即指纹或给出目录的名字）。

    Raises:
        ProductUIError: `data_workspace_missing`——给出的目录不在默认根下且不是状态目录，或目标
            不存在；以及`delete_workspace_state`的错误。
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
    """确认指纹一致且工作区没有运行中的宿主时，删除该工作区的全部会话数据。

    流程：
    1. 确认口令必须等于目录名；
    2. 目录名不能含路径分隔，目标必须是真实目录（不是符号链接），防止删到别处；
    3. 没有`runtime`子目录时直接整树删除；
    4. 否则持有状态宿主锁，删除锁目录以外的全部内容（锁被占用即拒绝，运行中的工作区不会被删）；
    5. 释放锁后删除整个目录（含锁目录）。Windows不能删除仍被打开的锁文件，所以分两步。

    Args:
        root: 状态目录所在的父目录。
        fingerprint: 要删除的目录名。
        confirm: 用户输入的确认口令。

    Raises:
        ProductUIError: `data_delete_unconfirmed`——口令不一致；`data_workspace_missing`——目标
            不存在或不安全；`data_workspace_busy`——状态锁被另一个进程持有；`data_delete_failed`
            ——取锁失败或删除时出现文件错误（此时可能已删除了一部分）。
    """

    # 1. 确认口令。
    if confirm != fingerprint:
        raise ProductUIError("data_delete_unconfirmed", f"确认删除请加上 --confirm {fingerprint}")
    # 2. 目标必须是根下的真实目录。
    target = root / fingerprint
    if Path(fingerprint).name != fingerprint or target.is_symlink() or not target.is_dir():
        raise ProductUIError("data_workspace_missing", "没有找到该工作区的数据")
    runtime = target / "runtime"
    try:
        # 3. 从未运行过宿主的目录没有锁，直接删除。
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
    """删除一个目录项：真实目录整树删除，文件与符号链接只删除链接本身。

    Args:
        path: 要删除的目录项。

    Raises:
        OSError: 删除失败。
    """
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def thread_diagnostics(thread: ThreadView) -> dict[str, object]:
    """生成一个会话的诊断摘要：只保留状态、错误码和用量；不含路径、提示词、模型输出或工具内容。

    Args:
        thread: 服务端返回的Thread元数据。

    Returns:
        `thread_id`、`turn_count`、`archived`与`latest_turn`（没有Turn时为None）；用量单位是
        Provider报告的Token数。
    """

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
    """读出工作区的全部Thread：先未归档，再已归档。

    与终端界面不同，这里没有总数上限，也不检查分页游标是否重复。

    Args:
        client: 已握手的客户端。

    Returns:
        全部Thread，未归档的在前，各自按服务端分页顺序。

    Raises:
        AgentSDKError: 读取失败。
    """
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

    Args:
        client: 已握手的客户端。
        thread: 要导出的Thread。

    Returns:
        全部事件的JSON形状（按别名序列化），按游标顺序。服务端声明还有更多但扫描位置没有推进
        时，在那里停止并返回已读到的事件。

    Raises:
        AgentSDKError: 页长减到1仍被拒绝，或其他读取错误。
    """
    events: list[dict[str, Any]] = []
    # 下一页的起始游标，以及当前使用的页长（事件个数）。
    cursor, limit = 0, _REPLAY_PAGE
    while True:

        def fetch(size: int, after: int = cursor) -> Awaitable[EventsReplayResult]:
            """读取游标之后的一页事件。

            Args:
                size: 页长，事件个数。
                after: 起始游标；默认值在定义时绑定本轮的`cursor`。

            Returns:
                发送`events/replay`的可等待对象。
            """
            return client.replay_events(thread.thread_id, after_cursor=after, limit=size)

        page, limit = await read_event_page(fetch, limit)
        events.extend(event.model_dump(mode="json", by_alias=True) for event in page.events)
        if not page.has_more or page.scanned_through <= cursor:
            return events
        cursor = page.scanned_through


def _write_private_json(path: Path, value: object) -> None:
    """把`value`写成缩进2格的JSON文件；只创建新文件，权限仅当前用户可读写，避免覆盖已有文件。

    Args:
        path: 输出文件路径。
        value: 可序列化为JSON的内容。

    Raises:
        FileExistsError: 文件已存在（`data_main`报`data_output_exists`）。
        OSError: 其他创建或写入失败。
    """

    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def _state_directory(workspace: Path, arguments: argparse.Namespace) -> Path:
    """给出导出与诊断要读的状态目录，与`harnessix code`同一规则。

    Args:
        workspace: 解析后的工作区目录。
        arguments: 解析后的参数。

    Returns:
        `--state-directory`的绝对路径；没有时由`cli._default_state_directory`按环境变量或工作区
        指纹给出默认目录。
    """

    if arguments.state_directory:
        return Path(arguments.state_directory).absolute()
    return _default_state_directory(workspace)


def _client(workspace: Path, arguments: argparse.Namespace) -> AgentClient:
    """按与`harnessix code`相同的规则拼出Agent Server命令，返回尚未握手的客户端。

    Args:
        workspace: 解析后的工作区目录。
        arguments: 解析后的参数：`config`、`profile`、`state_directory`。

    Returns:
        以子进程Transport连接的客户端，名称为`harnessix-data`；不设置Action配置。
    """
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

    做法是试取一次状态宿主独占锁并立即释放。

    Args:
        runtime: 状态目录下的`runtime`子目录；不存在时直接返回。

    Raises:
        ProductUIError: `data_workspace_busy`——锁被另一个进程持有。
        KernelError: 取锁的其他失败，原样抛出。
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


def _require_current_state(runtime: Path) -> None:
    """要求状态目录里没有旧版本写下的数据；有时直接拒绝，不启动读取会话的服务端。

    当前版本读不了旧版本写下的数据，服务端启动也会拒绝；在这里先只读检查一次，用户得到的是带清理
    办法的明确说明，而不是“无法读取会话”。

    Args:
        runtime: 状态目录下的`runtime`子目录；不存在时没有任何数据，直接返回。

    Raises:
        ProductUIError: `product_state_version_unsupported`——消息写明哪个Store由旧版本写入，以及
            用原版本导出、再用`harnessix data delete`清理的做法。
    """
    try:
        require_current_state_format(runtime)
    except KernelError as error:
        raise ProductUIError(error.code, error.message) from None


async def _read_threads(
    workspace: Path, arguments: argparse.Namespace, *, with_events: bool
) -> list[dict[str, object]]:
    """启动一个Agent Server读出工作区的会话，用完即关闭。

    启动服务端之前先确认工作区没有被另一个进程使用，再只读确认状态目录里没有旧版本写下的数据。

    Args:
        workspace: 解析后的工作区目录。
        arguments: 解析后的参数，决定配置、Profile与状态目录。
        with_events: 为True时返回每个Thread的快照与全部事件（导出用）；否则只返回诊断摘要。

    Returns:
        每个Thread一项：导出时为`thread`与`events`，否则为`thread_diagnostics`的摘要。

    Raises:
        ProductUIError: `data_workspace_busy`——工作区正被另一个Harnessix进程使用；
            `product_state_version_unsupported`——状态目录里有旧版本写下的数据。
        AgentSDKError: 服务端无法启动或读取失败。
    """
    runtime = _state_directory(workspace, arguments) / "runtime"
    _ensure_not_in_use(runtime)
    _require_current_state(runtime)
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
    """运行一次不要求终端界面的离线预检，返回报告的JSON形状。

    Args:
        arguments: 解析后的参数：`workspace`、`config`、`profile`、`state_directory`。

    Returns:
        预检报告的JSON形状，与`harnessix code doctor --json`相同。
    """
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
    """读出已安装的harnessix包版本。

    Returns:
        包元数据里的版本号；没有安装包元数据（例如从源码直接运行）时为`unknown`。
    """
    try:
        return version("harnessix")
    except PackageNotFoundError:
        return "unknown"


def _diagnostics(arguments: argparse.Namespace) -> dict[str, object]:
    """生成诊断信息：版本、平台、预检报告与各会话的状态摘要；读不出会话时只记错误码，不中断。

    Args:
        arguments: 解析后的参数。

    Returns:
        `spec_version`为`harnessix.diagnostics/v1`的字典；读到会话时含`threads`，读取失败时含
        `threads_error`（错误码，例如`data_workspace_busy`）。
    """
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
    """构造`harnessix data`的参数解析器。

    子命令：`list`（可给`--state-directory`）；`delete`（`--workspace`与`--fingerprint`二选一，
    必须给`--confirm`）；`export`与`diagnostics`（工作区默认当前目录，必须给`--output`）。

    Returns:
        新的解析器。
    """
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
    """生成导出或诊断的回执；一个会话也没读到时指出查的是哪个状态目录，空结果不等于没有问题。

    Args:
        output: 已写入的输出文件。
        threads: 读到的会话列表；诊断读取失败时为None。
        workspace: 解析后的工作区目录。
        arguments: 解析后的参数。

    Returns:
        含`written`的字典；`threads`是空列表时另含`threads`（0）、`state_directory`与`note`。
    """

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
    """执行子命令并返回要打印的结果；`export`与`diagnostics`把内容写入新文件，只返回回执。

    Args:
        arguments: 解析后的参数。

    Returns:
        `list`为各数据目录；`delete`为一项`{"deleted": 目录名}`；`export`与`diagnostics`为一项回执。

    Raises:
        ProductUIError: 各子命令的拒绝（如`data_delete_unconfirmed`、`data_workspace_busy`；
            导出时状态目录里有旧版本数据为`product_state_version_unsupported`）。
        FileExistsError: 输出文件已存在。
        AgentSDKError: 导出时服务端无法启动或读取失败。
    """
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
