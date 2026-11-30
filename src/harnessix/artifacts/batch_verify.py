"""模型历史Artifact引用的批量验证：共享连接与快照，逐引用语义与单条路径一致。

同一存储对象核对过的正文只完整核对一次（ADR 0158）：之后的步骤照常核对记录归属、来源认证、清单、
是否过期与正文SHA-256，跳过记录解析、公开输出的密钥扫描与分页、省略覆盖——这些对同一份正文、
同一保护范围与已提交的历史，结果不会变。此前每一步都重做，耗时随会话里累计的输出线性增长。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Protocol
from uuid import UUID
from weakref import WeakKeyDictionary

import aiosqlite

from harnessix.artifacts import sqlite as artifact_sqlite
from harnessix.artifacts.contracts import (
    ArtifactOmittedField,
    ArtifactRef,
    HistoryArtifactPurpose,
    HistoryReferenceCheck,
)
from harnessix.artifacts.persistence import ARTIFACT_READ_SELECT
from harnessix.artifacts.ports import ArtifactAccessScope, ArtifactReferenceVerifier
from harnessix.artifacts.sqlite import _HISTORY_ARTIFACT_PURPOSES, SQLiteArtifactStore
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.thread.models import Thread

# 一次IN查询最多带这么多个Artifact标识。
_ROW_CHUNK = 100
# 每个存储对象最多记住这么多份已完整核对的引用；超出时全部忘掉，之后按首次核对重做。
MAX_VERIFIED_REFERENCES = 4096
# 存储对象与它的公开输出保护同生命周期：对象释放后记录随之消失，不跨进程或跨存储沿用。
_VERIFIED: WeakKeyDictionary[SQLiteArtifactStore, set[str]] = WeakKeyDictionary()


class _ReferenceBinding(Protocol):
    """历史引用绑定的最小结构；避免artifacts反向依赖context模块。"""

    @property
    def artifact(self) -> ArtifactRef:
        """被引用的Artifact清单。"""
        ...

    @property
    def purpose(self) -> HistoryArtifactPurpose:
        """这条引用声明的用途。"""
        ...


class _PreparedReference(Protocol):
    """context准备的单条历史引用的最小结构。"""

    @property
    def owner_thread_id(self) -> UUID | None:
        """Artifact所属的Thread；`None`表示当前Thread，经Fork继承的引用指向来源Thread。"""
        ...

    @property
    def call_id(self) -> UUID:
        """引用所在结果对应的工具调用。"""
        ...

    @property
    def binding(self) -> _ReferenceBinding:
        """被引用的Artifact清单及其用途。"""
        ...

    @property
    def omitted_field(self) -> ArtifactOmittedField | None:
        """模型视图里因有存档而省略的结果字段；没有省略时为`None`。"""
        ...


async def _fetch_rows(
    database: aiosqlite.Connection,
    entries: Sequence[HistoryReferenceCheck],
    workspace_scope: str,
) -> dict[str, aiosqlite.Row]:
    """按分批IN查询取回全部候选归属行，调用方负责事务边界。"""

    rows: dict[str, aiosqlite.Row] = {}
    identities = sorted({str(entry.reference.artifact_id) for entry in entries})
    for start in range(0, len(identities), _ROW_CHUNK):
        chunk = identities[start : start + _ROW_CHUNK]
        marks = ", ".join("?" for _ in chunk)
        cursor = await database.execute(
            f"{ARTIFACT_READ_SELECT} WHERE artifact_id IN ({marks}) "  # noqa: S608
            "AND workspace_scope = ?",
            (*chunk, workspace_scope),
        )
        for row in await cursor.fetchall():
            rows[row["artifact_id"]] = row
    return rows


async def _check_entry(
    store: SQLiteArtifactStore,
    rows: dict[str, aiosqlite.Row],
    snapshots: dict[UUID, Thread | None],
    entry: HistoryReferenceCheck,
    verified: set[str],
    key: str,
) -> None:
    """按单条路径的精确顺序与错误码检查一条引用；已完整核对过的只再核对正文是否还是同一份。"""

    record = rows.get(str(entry.reference.artifact_id))
    if record is None or record["thread_id"] != str(entry.owner_thread_id):
        raise KernelError("artifact_not_found", "Artifact不存在或不属于当前作用域")
    if entry.purpose != "artifact_page" and (
        record["call_id"] != str(entry.call_id) or record["purpose"] != entry.purpose
    ):
        raise KernelError("artifact_not_found", "Artifact不存在或不属于当前作用域")
    thread = snapshots[entry.owner_thread_id]
    if thread is None:
        raise KernelError("artifact_corrupt", "Artifact归属不存在")
    store._publication.require_proof(record)  # noqa: SLF001
    try:
        stored = store._reference(record, thread)  # noqa: SLF001
    except KernelError as error:
        if error.code == "artifact_unreferenced":
            raise KernelError("artifact_not_found", "Artifact不存在或不属于当前作用域") from None
        raise
    if stored != entry.reference:
        raise KernelError("artifact_corrupt", "Artifact引用与已提交manifest不一致")
    if key in verified:
        _require_same_body(record, stored)
        return
    lines = store._body(record, thread, stored)  # noqa: SLF001
    await store._publication.check_body(record["body"], purpose=record["purpose"])  # noqa: SLF001
    if entry.purpose == "artifact_page":
        store._verify_page(thread, entry.call_id, stored, lines)  # noqa: SLF001
    if entry.omitted_field is not None:
        if entry.purpose != "tool_result" or not stored.complete:
            raise KernelError("artifact_corrupt", "局部Artifact不能证明结果省略")
        store._verify_coverage(thread, entry.call_id, lines, entry.omitted_field)  # noqa: SLF001
    if len(verified) >= MAX_VERIFIED_REFERENCES:
        verified.clear()
    verified.add(key)


def _verified_key(entry: HistoryReferenceCheck, workspace_scope: str) -> str:
    """一条引用的完整身份：作用域、归属、调用、用途、省略字段与整份清单（含SHA-256与过期时间）。"""

    return ":".join(
        (
            workspace_scope,
            str(entry.owner_thread_id),
            str(entry.call_id),
            entry.purpose,
            entry.omitted_field or "-",
            entry.reference.model_dump_json(),
        )
    )


def _require_same_body(record: aiosqlite.Row, ref: ArtifactRef) -> None:
    """与完整核对相同的状态、过期与SHA-256检查及错误码，不再解析记录或扫描正文。"""

    body = record["body"]
    expired = record["state"] == "expired" or ref.expires_at <= artifact_sqlite.utc_now()
    if expired:
        raise KernelError("artifact_expired", "Artifact 已过期")
    if record["state"] != "published" or not isinstance(body, bytes):
        raise KernelError("artifact_corrupt", "Artifact状态或正文不存在")
    if len(body) != ref.size_bytes or hashlib.sha256(body).hexdigest() != ref.sha256:
        raise KernelError("artifact_corrupt", "Artifact 正文校验失败")


async def verify_references(
    store: SQLiteArtifactStore,
    entries: Sequence[HistoryReferenceCheck],
    *,
    workspace_scope: str,
) -> None:
    """一次连接与每归属一次快照完成同步骤全部历史引用验证。"""

    if not entries:
        return
    for entry in entries:
        if entry.purpose not in _HISTORY_ARTIFACT_PURPOSES:
            raise KernelError("artifact_invalid", "Artifact用途不符合契约")
    async with store.session._connection() as database:  # noqa: SLF001
        await database.execute("BEGIN")
        rows = await _fetch_rows(database, entries, workspace_scope)
        snapshots: dict[UUID, Thread | None] = {}
        for entry in entries:
            if entry.owner_thread_id not in snapshots:
                snapshots[entry.owner_thread_id] = await store.session._snapshot(  # noqa: SLF001
                    database, entry.owner_thread_id
                )
        verified = _VERIFIED.setdefault(store, set())
        # 记住的结果只在公开输出保护仍然有效时可用：先用空正文确认一次，
        # 作用域关闭后与完整核对一样拒绝。
        await store._publication.check_body(b"")  # noqa: SLF001
        for entry in entries:
            key = _verified_key(entry, workspace_scope)
            await _check_entry(store, rows, snapshots, entry, verified, key)


def _entry(reference: _PreparedReference, thread: Thread) -> HistoryReferenceCheck:
    """把context准备的历史引用转换为批量验证输入。"""

    return HistoryReferenceCheck(
        owner_thread_id=reference.owner_thread_id or thread.thread_id,
        call_id=reference.call_id,
        reference=reference.binding.artifact,
        purpose=reference.binding.purpose,
        omitted_field=reference.omitted_field,
    )


async def verify_history_references(
    verifier: ArtifactReferenceVerifier,
    access: ArtifactAccessScope,
    thread: Thread,
    references: Sequence[_PreparedReference],
    token: CancelToken,
) -> None:
    """验证当前步骤全部历史引用；SQLite存储走共享批量读取，其他Verifier回退逐条路径。"""

    scope = await token.run(access.artifact_workspace_scope(thread.workspace, token))
    if isinstance(verifier, SQLiteArtifactStore):
        entries = tuple(_entry(reference, thread) for reference in references)
        token.checkpoint()
        await token.run(verify_references(verifier, entries, workspace_scope=scope))
        token.checkpoint()
        return
    for reference in references:
        token.checkpoint()
        await token.run(
            verifier.verify_reference(
                reference.owner_thread_id or thread.thread_id,
                reference.call_id,
                reference.binding.artifact,
                workspace_scope=scope,
                purpose=reference.binding.purpose,
                omitted_field=reference.omitted_field,
            )
        )
        token.checkpoint()
