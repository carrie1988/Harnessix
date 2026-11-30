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
from harnessix.artifacts.sqlite import (
    _HISTORY_ARTIFACT_PURPOSES,
    SQLiteArtifactStore,
    _is_row_published_by,
)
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
    """按分批IN查询取回全部候选归属行，调用方负责事务边界。

    Artifact ID去重排序后每`_ROW_CHUNK`个一批查询，条件同时限定Workspace Scope；Thread归属与
    调用、用途留给逐条检查。

    Args:
        database: 调用方读事务的连接。
        entries: 待核对的引用。
        workspace_scope: 当前Workspace能力给出的Scope。

    Returns:
        Artifact ID字符串到存档行的映射；库里没有或Scope不同的ID不在其中。
    """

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
    """按单条路径的精确顺序与错误码检查一条引用；已完整核对过的只再核对正文是否还是同一份。

    步骤与`SQLiteArtifactStore.verify_reference`相同，并复用它的各个步骤函数：

    1. 存档行存在且属于`entry.owner_thread_id`；用途不是`artifact_page`时，存档行还必须由
       `entry.call_id`以`entry.purpose`发布。否则抛出`artifact_not_found`。
    2. 归属Thread的快照存在（否则`artifact_corrupt`），存档行带有匹配的证明，行内Manifest被
       Session引用且等于`entry.reference`。
    3. 若`key`已在`verified`里，只用`_require_same_body`确认正文仍是同一份，然后结束。
    4. 否则完整核对正文与公开输出保护，按用途补充证明，通过后把`key`记入`verified`；
       `verified`已有`MAX_VERIFIED_REFERENCES`条时先清空再记入。

    Args:
        store: 被核对的Artifact存储。
        rows: `_fetch_rows`取回的存档行。
        snapshots: 归属Thread ID到同一读事务内快照的映射；快照不存在时值为None。
        entry: 待核对的一条引用。
        verified: 本存储已完整核对过的引用身份集合，本函数会向其加入`key`。
        key: `entry`的完整身份（`_verified_key`）。

    Raises:
        KernelError: `artifact_not_found`、`artifact_expired`、`artifact_corrupt`、
            `artifact_publication_unproven`，以及保护检查拒绝正文时的错误码；与单条路径相同。
    """

    record = rows.get(str(entry.reference.artifact_id))
    if record is None or record["thread_id"] != str(entry.owner_thread_id):
        raise KernelError("artifact_not_found", "Artifact不存在或不属于当前作用域")
    if entry.purpose != "artifact_page" and not _is_row_published_by(
        record, entry.call_id, entry.purpose
    ):
        raise KernelError("artifact_not_found", "Artifact不存在或不属于当前作用域")
    thread = snapshots[entry.owner_thread_id]
    if thread is None:
        raise KernelError("artifact_corrupt", "Artifact归属不存在")
    stored = store._prove_reference(record, thread)  # noqa: SLF001
    if stored != entry.reference:
        raise KernelError("artifact_corrupt", "Artifact引用与已提交manifest不一致")
    if key in verified:
        _require_same_body(record, stored)
        return
    lines = store._body(record, thread, stored)  # noqa: SLF001
    await store._publication.check_body(record["body"], purpose=record["purpose"])  # noqa: SLF001
    store._verify_purpose_proofs(  # noqa: SLF001
        thread, entry.call_id, entry.purpose, stored, lines, entry.omitted_field
    )
    if len(verified) >= MAX_VERIFIED_REFERENCES:
        verified.clear()
    verified.add(key)


def _verified_key(entry: HistoryReferenceCheck, workspace_scope: str) -> str:
    """一条引用的完整身份：作用域、归属、调用、用途、省略字段与整份清单（含SHA-256与过期时间）。

    Args:
        entry: 待核对的引用。
        workspace_scope: 当前Workspace Scope。

    Returns:
        以`:`连接的字符串；没有省略字段时该段为`-`。任一组成部分不同即是另一条引用。
    """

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
    """与完整核对相同的状态、过期与SHA-256检查及错误码，不再解析记录或扫描正文。

    过期判断使用`sqlite.utc_now`，与完整核对共用同一个时钟（测试替换它时两条路径一致）。

    Args:
        record: 存档行。
        ref: 已证明被Session引用的Manifest。

    Raises:
        KernelError: `artifact_expired`已回收或已到过期时间；`artifact_corrupt`状态不是
            `published`、正文缺失，或长度、SHA-256与Manifest不符。
    """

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
    """一次连接与每归属一次快照完成同步骤全部历史引用验证。

    流程：
    1. 没有引用时直接返回；任一引用的用途不在合同内时以`artifact_invalid`拒绝；
    2. 打开一个读事务，分批取回全部候选行，每个归属Thread只取一次快照；
    3. 用空正文确认公开输出保护仍然有效（作用域关闭后拒绝）；
    4. 按原顺序逐条核对（`_check_entry`），第一条失败即抛错。

    Args:
        store: SQLite Artifact存储。
        entries: 待核对的引用，按模型历史顺序。
        workspace_scope: 当前Workspace能力给出的Scope。

    Raises:
        KernelError: `artifact_invalid`用途不合法；其余与
            `SQLiteArtifactStore.verify_reference`相同。
    """

    if not entries:
        return
    for entry in entries:
        if entry.purpose not in _HISTORY_ARTIFACT_PURPOSES:
            raise KernelError("artifact_invalid", "Artifact用途不符合契约")
    # 同一读事务内取全部行与快照，逐条核对不跨快照。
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
    """把context准备的历史引用转换为批量验证输入。

    Args:
        reference: context准备的一条历史引用。
        thread: 当前Thread；引用没有声明归属Thread时用它的ID。

    Returns:
        批量验证输入。
    """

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
    """验证当前步骤全部历史引用；SQLite存储走共享批量读取，其他Verifier回退逐条路径。

    在每次Provider请求之前调用；全部引用都成立才返回，任一失败、取消都发生在发网之前。

    Args:
        verifier: Artifact引用验证端口。
        access: 给出当前Workspace能力Scope的端口。
        thread: 当前Thread。
        references: 本步模型历史里的全部Artifact引用。
        token: 本轮的取消令牌；每个等待都在`token.run`下进行。

    Raises:
        KernelError: 任一引用不成立时的错误码，见`SQLiteArtifactStore.verify_reference`。
        TurnCancelled: 本轮被取消。
    """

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
