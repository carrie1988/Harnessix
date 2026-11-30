"""MCP Server信任记录（ADR 0127）：按Server保存用户确认时的定义指纹，定义一变即视为未信任。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from harnessix.product_config.private_json import serialized_update, write_private_json

# 信任记录文件的格式版本；读取时版本不同的文件按没有记录处理。
_SPEC_VERSION = "harnessix.mcp-trust/v1"
# 合法指纹的格式（整体匹配）：64 位小写十六进制；不合格的记录项读取时丢弃。
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")

# trusted：记录的指纹与当前定义一致；untrusted：没有记录；changed：有记录但定义已变。
McpTrustState = Literal["trusted", "untrusted", "changed"]


def mcp_trust_path(home: Path | None = None) -> Path:
    """信任记录文件的位置：用户主目录下的`.harnessix/mcp-trust.json`；不创建文件。

    Args:
        home: 用户主目录；`None`表示取`Path.home()`。

    Returns:
        信任记录文件路径。
    """
    return (home or Path.home()) / ".harnessix" / "mcp-trust.json"


def load_mcp_trust(store: Path) -> dict[str, str]:
    """读取信任记录；文件缺失或损坏都按没有信任记录处理：宁可不启动，也不放过无法核对的记录。

    文件格式：`{"spec_version": "harnessix.mcp-trust/v1", "servers": {"<Server标识>": "<指纹>"}}`。

    Args:
        store: 信任记录文件路径。

    Returns:
        Server标识到指纹的字典；文件不存在、读不了、不是合法JSON、版本不同或`servers`不是对象时
        为空字典；单个键或值不合格的记录项被丢弃。
    """

    try:
        document = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(document, dict) or document.get("spec_version") != _SPEC_VERSION:
        return {}
    servers = document.get("servers")
    if not isinstance(servers, dict):
        return {}
    return {
        server_id: fingerprint
        for server_id, fingerprint in servers.items()
        if isinstance(server_id, str)
        and isinstance(fingerprint, str)
        and _FINGERPRINT.fullmatch(fingerprint)
    }


def mcp_trust_state(server_id: str, fingerprint: str, records: dict[str, str]) -> McpTrustState:
    """比较Server当前定义的指纹与信任记录，给出它的信任状态。

    Args:
        server_id: MCP Server的标识。
        fingerprint: 当前定义的指纹。
        records: `load_mcp_trust`读出的记录（Server标识到指纹）。

    Returns:
        没有记录时为`untrusted`；记录与当前指纹相同时为`trusted`；不同时为`changed`。
    """
    recorded = records.get(server_id)
    if recorded is None:
        return "untrusted"
    return "trusted" if recorded == fingerprint else "changed"


def trust_mcp_server(store: Path, server_id: str, fingerprint: str) -> None:
    """把Server当前定义的指纹写入信任记录，覆盖它原有的记录。

    读出、修改、写回在跨进程锁内完成，同时确认信任的几个进程不会互相覆盖；其他Server的记录保留。

    Args:
        store: 信任记录文件路径。
        server_id: 要信任的Server标识。
        fingerprint: 该Server当前定义的指纹。

    Raises:
        PrivateJsonBusy: 等待上限内没有取得记录文件的更新锁。
        OSError: 记录文件无法写入；原文件保持不变。
    """
    with serialized_update(store):
        records = load_mcp_trust(store) | {server_id: fingerprint}
        write_private_json(store, {"spec_version": _SPEC_VERSION, "servers": records})


def untrust_mcp_server(store: Path, server_id: str) -> bool:
    """从信任记录里删除一个Server；同样在跨进程锁内完成。

    Args:
        store: 信任记录文件路径。
        server_id: 要取消信任的Server标识。

    Returns:
        原先有记录并已删除时为True；本来就没有记录时为False，文件不改动。

    Raises:
        PrivateJsonBusy: 等待上限内没有取得记录文件的更新锁。
        OSError: 记录文件无法写入；原文件保持不变。
    """
    with serialized_update(store):
        records = load_mcp_trust(store)
        if records.pop(server_id, None) is None:
            return False
        write_private_json(store, {"spec_version": _SPEC_VERSION, "servers": records})
    return True
