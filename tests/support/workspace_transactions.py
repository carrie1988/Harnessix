"""测试夹具：用产品的当前规划器规划Workspace事务，并像产品一样给测试的Store与Router接上父目录历史。

产品只用`prepare_workspace_transaction_v2`规划事务（带父目录历史的Snapshot v2；第1版规划器已随
ADR 0200删除）。它要求父目录历史的CAS读写端口：要保存的事务必须把端口指向同一个
`SQLiteWorkspaceTransactionStore`，Store编码与解码记录时才能读到这些历史Blob；只检查规划结果的测试
可以用内存CAS。补丁与回滚的Route同样要求Router提供父目录历史端口（`snapshot_ports`），保存这类Route
的执行计划库与审计库要能经同一个CAS读回父目录历史（`history_reader`）；产品装配总是这样接线。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Protocol
from uuid import UUID

from harnessix.delivery.planner import DesiredWorkspaceFile, PreparedWorkspaceTransaction
from harnessix.delivery.planner_v2 import prepare_workspace_transaction_v2
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.trusted_actions.router import ActionPlanningContext
from harnessix.workspace.blob_read_control import WorkspaceBlobReader
from harnessix.workspace.contracts import PlatformKind
from harnessix.workspace.snapshot_ports import WorkspaceSnapshotPorts


class BlobStore(Protocol):
    """规划器需要的CAS读写端口：`SQLiteWorkspaceTransactionStore`或`MemoryBlobs`。"""

    def put_blob(self, digest: str, body: bytes) -> None:
        """耐久写入一个Blob。"""

    def blob(self, digest: str) -> bytes:
        """按摘要读出一个Blob。"""


class MemoryBlobs:
    """只在内存里的CAS，供不保存事务、只检查规划结果的测试使用。"""

    def __init__(self) -> None:
        """创建空的CAS。"""
        self.items: dict[str, bytes] = {}

    def put_blob(self, digest: str, body: bytes) -> None:
        """按摘要保存正文。"""
        self.items[digest] = body

    def blob(self, digest: str) -> bytes:
        """按摘要读出正文；不存在时抛出KeyError。"""
        return self.items[digest]


def _no_checkpoint() -> None:
    """不检查取消与期限。"""


def prepare_transaction(
    root: str | Path,
    desired: Mapping[str, DesiredWorkspaceFile],
    *,
    request_id: str,
    blobs: BlobStore | None = None,
    transaction_id: UUID | None = None,
    now: datetime | None = None,
    platform: PlatformKind | None = None,
    checkpoint: Callable[[], None] = _no_checkpoint,
) -> PreparedWorkspaceTransaction:
    """用当前规划器规划一笔事务；父目录历史写入`blobs`（缺省为新的内存CAS）。

    要把结果交给某个Store保存时，`blobs`必须是那个Store。
    """
    store = MemoryBlobs() if blobs is None else blobs
    return prepare_workspace_transaction_v2(
        root,
        desired,
        request_id=request_id,
        checkpoint=checkpoint,
        write_blob=store.put_blob,
        read_blob=store.blob,
        transaction_id=transaction_id,
        now=now,
        platform=platform,
    )


def snapshot_ports(transactions: SQLiteWorkspaceTransactionStore) -> WorkspaceSnapshotPorts:
    """与产品Router相同的父目录历史端口：读写都经同一个事务账本的CAS。"""
    return WorkspaceSnapshotPorts(
        transactions.put_blob, transactions.blob, transactions.controlled_blob
    )


def history_reader(transactions: SQLiteWorkspaceTransactionStore) -> WorkspaceBlobReader:
    """与产品相同的父目录历史读取端口，供执行计划库与审计库读回带父目录历史的Route。"""
    return WorkspaceBlobReader(transactions.blob, transactions.controlled_blob)


def patch_context(
    context: ActionPlanningContext, transactions: SQLiteWorkspaceTransactionStore
) -> ActionPlanningContext:
    """补丁与回滚的规划Context：与产品装配相同，带上经事务账本CAS的父目录历史端口。"""
    return replace(context, snapshot_ports=snapshot_ports(transactions))
