"""工作区信任：首次在某目录运行前取得用户确认，避免恶意仓库的指令文件被直接加载。

确认结果记录在用户配置目录；沙箱内命令不能读写该目录。信任一个目录即信任其子目录。
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

from harnessix.product_config.private_json import serialized_update, write_private_json

# 这个环境变量的值为1时，本次运行把工作区视为已信任：不询问，也不记录。
TRUST_ENVIRONMENT = "HARNESSIX_TRUST_WORKSPACE"
# 信任记录文件的格式版本；版本不符的文件按没有信任记录处理。
_SPEC_VERSION = "harnessix.trusted-workspaces/v1"


def trust_store_path() -> Path:
    """给出信任记录文件的位置。

    Returns:
        `~/.harnessix/trusted-workspaces.json`；不检查是否存在。
    """
    return Path.home() / ".harnessix" / "trusted-workspaces.json"


def _load(store: Path) -> tuple[Path, ...]:
    """读取已信任目录；文件缺失或损坏都按没有信任记录处理。

    Args:
        store: 信任记录文件。

    Returns:
        记录里的绝对路径；文件缺失、不是合法JSON、版本不符或没有列表时为空元组，非字符串或相对
        路径的条目被跳过。
    """

    try:
        document = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(document, dict) or document.get("spec_version") != _SPEC_VERSION:
        return ()
    entries = document.get("workspaces")
    if not isinstance(entries, list):
        return ()
    return tuple(
        Path(item) for item in entries if isinstance(item, str) and Path(item).is_absolute()
    )


def is_trusted(workspace: Path, store: Path) -> bool:
    """判断工作区（解析符号链接之后）是否位于某个已信任目录之内。

    Args:
        workspace: 工作区路径。
        store: 信任记录文件。

    Returns:
        解析后的工作区等于或位于某个已信任目录之下时为True。
    """
    resolved = workspace.resolve()
    return any(resolved.is_relative_to(entry) for entry in _load(store))


def remember_trust(workspace: Path, store: Path) -> None:
    """把工作区（解析后的路径）加入信任记录。

    用临时文件加原子替换写入，文件只允许当前用户读写；几个进程同时确认时逐个合并，不丢记录。

    Args:
        workspace: 用户确认信任的工作区。
        store: 信任记录文件。

    Raises:
        OSError: 写入失败或跨进程锁忙（`PrivateJsonBusy`）。
    """

    with serialized_update(store):
        entries = {str(item) for item in _load(store)} | {str(workspace.resolve())}
        write_private_json(store, {"spec_version": _SPEC_VERSION, "workspaces": sorted(entries)})


def _notice(workspace: Path) -> str:
    """生成询问前写到stderr的说明：会读取哪些文件、会做什么。

    Args:
        workspace: 工作区路径，原样写进说明。

    Returns:
        多行中文说明。
    """
    return (
        f"Harnessix 将在这个目录工作：{workspace}\n"
        "- 目录里的 AGENTS.md 等指令文件会被读取，并发送给你配置的模型\n"
        "- 沙箱内的命令会自动执行，并可以修改这个目录里的文件\n"
        "只信任你自己的或来源可靠的代码。"
    )


def confirm_workspace_trust(
    workspace: Path,
    *,
    assume_trusted: bool = False,
    store: Path | None = None,
    environ: Mapping[str, str] | None = None,
    interactive: bool | None = None,
    read_answer: Callable[[str], str] = input,
) -> bool:
    """已信任或本次显式信任时返回True；交互确认后记录，非交互且未信任时返回False。

    Args:
        workspace: 要使用的工作区目录。
        assume_trusted: 本次运行直接视为已信任（命令行显式给出），不询问也不记录。
        store: 信任记录文件；省略时用默认位置。
        environ: 环境变量；省略时用进程环境。
        interactive: 是否可以询问用户；省略时看标准输入是不是终端。
        read_answer: 读取用户回答的函数。

    Returns:
        True表示可以继续：工作区不是目录（交给启动预检报告）、已信任、本次显式信任，或用户回答
        y/yes（记录写不进去时也继续，只提示下次还会询问）。False表示不继续：非交互且未信任（stderr
        说明怎样信任）、输入被中断或用户没有同意。
    """

    if not workspace.is_dir():
        # 目录不存在时交给启动预检报告，这里不输出路径。
        return True
    target = store if store is not None else trust_store_path()
    variables = os.environ if environ is None else environ
    if assume_trusted or variables.get(TRUST_ENVIRONMENT) == "1" or is_trusted(workspace, target):
        return True
    if not (sys.stdin.isatty() if interactive is None else interactive):
        print(
            "当前工作区尚未被信任。请先在终端里运行 harnessix code 确认，"
            "或给 harnessix exec 加上 --trust-workspace。",
            file=sys.stderr,
        )
        return False
    print(_notice(workspace), file=sys.stderr)
    try:
        answer = read_answer("信任此目录并继续吗？[y/N]: ")
    except (EOFError, KeyboardInterrupt):
        return False
    if answer.strip().lower() not in {"y", "yes"}:
        return False
    try:
        remember_trust(workspace, target)
    except OSError:
        # 用户已经明确确认，本次照常继续；只是记录没写下来，下次还会询问。
        print("信任记录没有保存成功，下次打开这个目录时还会询问。", file=sys.stderr)
    return True
