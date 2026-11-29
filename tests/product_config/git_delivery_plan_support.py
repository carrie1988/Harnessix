"""正式交付计划测试的真实原 CAS 夹具；不签发批准或执行 Git 外部写入。"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime

from harnessix.execution.contracts import (
    canonical_digest,
)

# 夹具默认声明宿主平台：部分用例把宿主上的真实观察装进计划，声明平台必须与之相同。
HOST_PLATFORM = "windows" if os.name == "nt" else "posix"

NOW = datetime(2026, 10, 7, 8, 9, 10, tzinfo=UTC)
ZERO = "0" * 64
IMPLEMENTATION = "d" * 64


def canonical_bytes(payload):
    """独立生成规范预期字节，不调用受测 Wire 编码器。"""
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def sealed(kind, payload, field="fingerprint"):
    """先构造完整字段重算摘要，再经正式 JSON 验证器深层重建。"""
    candidate = kind.model_construct(**payload, **{field: ZERO})
    digest = canonical_digest(candidate.model_dump(mode="json", exclude={field}, warnings="error"))
    return kind.model_validate_json(
        candidate.model_copy(update={field: digest}).model_dump_json(), strict=True
    )


def rehash(payload, field="fingerprint"):
    """只重算当前对象摘要；不掩盖嵌套摘要或跨字段的错误。"""
    payload[field] = canonical_digest(
        {key: value for key, value in payload.items() if key != field}
    )
    return payload


def _worktree_parent(tmp_path, platform):
    """父目录按声明平台的路径写法给出；声明平台与宿主不同时用固定路径（计划只是声明，不落盘）。"""
    if platform == HOST_PLATFORM:
        return str(tmp_path / "worktrees")
    return r"C:\Harnessix\worktrees" if platform == "windows" else "/harnessix/worktrees"


def observe_state(case):
    """冻结 DB、CAS 及 Workspace 字节/写时间，不把只读访问时间算作写入。"""
    store = case.cas.store
    rows = tuple(store._db.iterdump())
    files = tuple(
        (
            str(path.relative_to(root)),
            path.stat().st_ino,
            path.stat().st_mtime_ns,
            path.stat().st_mode,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for root in (store._root, case.workspace_root)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    )
    return rows, store._db.total_changes, files
