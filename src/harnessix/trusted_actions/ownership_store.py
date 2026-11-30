"""可信Action所有权存储：跨进程宿主文件锁与持久代次（Generation）栅栏。

两层保护：`<库路径>.runtime.lock`上的独占文件锁保证同一时刻只有一个宿主进程持有所有权；库里的
`owner_generation`与`owner_token_sha256`在每次取得所有权时更新，之后每次写入都核对它们，使已被
取代的宿主（即使进程还活着）无法再写入。
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.domain.file_lock import acquire_exclusive_file_lock
from harnessix.domain.models import utc_now
from harnessix.trusted_actions.recovery_contracts import (
    ActionRuntimeFence,
)
from harnessix.workspace.terminal_read_control import require_store_write_allowed


def initialize_action_owner_schema(database: sqlite3.Connection) -> None:
    """为审计库写入Owner代次元数据的初值；已有的值不覆盖，因此每次读写打开都可重复调用。

    初始代次是`0`，Token摘要是64个`0`；第一次`runtime_owner()`把代次改为1。

    Args:
        database: 审计库的读写连接；元数据表`action_audit_metadata`必须已存在。

    Raises:
        sqlite3.Error: 写入元数据失败。
    """

    database.execute("INSERT OR IGNORE INTO action_audit_metadata VALUES ('owner_generation', '0')")
    database.execute(
        "INSERT OR IGNORE INTO action_audit_metadata VALUES ('owner_token_sha256', ?)",
        ("0" * 64,),
    )


class ActionOwnerFenceMixin:
    """在写入前核对当前Store持有的所有权仍是库里记录的那一份，拒绝已被取代的宿主写入。"""

    # 审计库的SQLite连接。
    _db: sqlite3.Connection
    # 为True时没有所有权的写入以`action_runtime_owner_required`被拒绝；为False时允许无所有权写入。
    _require_runtime_owner: bool
    # 当前持有的所有权；只在`runtime_owner()`的`with`块内不为None。
    _runtime_fence: ActionRuntimeFence | None

    @staticmethod
    def _token_digest(token: str) -> str:
        """计算Token的SHA-256；库里只保存这个摘要，不保存Token原文。

        Args:
            token: Token原文，64 个十六进制字符（只含ASCII）。

        Returns:
            64 位小写十六进制的SHA-256摘要。

        Raises:
            UnicodeEncodeError: `token`含非ASCII字符。
        """
        import hashlib

        return hashlib.sha256(token.encode("ascii")).hexdigest()

    def _assert_runtime_owner(self) -> ActionRuntimeFence | None:
        """在每次写入事务开始后调用：先拒绝末端读取作用域内的写入，再核对所有权。

        Returns:
            当前有效的所有权；Store不要求所有权且当前未持有时为None。

        Raises:
            KernelError: `terminal_read_write_denied`本Store处于同步末端读取作用域内；
                其余见`_read_runtime_owner`。
        """
        require_store_write_allowed(self)
        return self._read_runtime_owner()

    def _read_runtime_owner(
        self, *, database: sqlite3.Connection | None = None
    ) -> ActionRuntimeFence | None:
        """核对内存里的所有权与库里记录的代次、Token摘要一致；不检查写准入。

        Args:
            database: 读取元数据用的连接；None时用本Store的连接。当前产品代码与测试都不传入。

        Returns:
            当前有效的所有权；没有持有所有权且Store不要求所有权时为None。

        Raises:
            KernelError: `action_runtime_owner_required`未持有所有权而Store要求所有权；
                `action_runtime_fence_lost`库里的代次或Token摘要已被另一个宿主更新。
        """
        fence = self._runtime_fence
        if fence is None:
            if self._require_runtime_owner:
                raise KernelError("action_runtime_owner_required", "Action写入需要活跃Runtime宿主")
            return None
        connection = self._db if database is None else database
        rows = dict(
            connection.execute(
                "SELECT key, value FROM action_audit_metadata "
                "WHERE key IN ('owner_generation', 'owner_token_sha256')"
            ).fetchall()
        )
        if rows.get("owner_generation") != str(fence.generation) or rows.get(
            "owner_token_sha256"
        ) != self._token_digest(fence.token):
            raise KernelError("action_runtime_fence_lost", "Action Runtime所有权已经失效")
        return fence


class ActionOwnershipStoreMixin(ActionOwnerFenceMixin):
    """提供取得宿主所有权的`runtime_owner()`：文件锁加持久代次；由`SQLiteActionAuditStore`继承。"""

    # 审计库文件路径；锁文件是它加后缀`.runtime.lock`。
    _path: Path

    @contextmanager
    def runtime_owner(self) -> Iterator[ActionRuntimeFence]:
        """取得审计库的宿主所有权，在`with`块内有效。

        先非阻塞地取得`<库路径>.runtime.lock`上的独占文件锁（同一时刻只有一个宿主进程），再在库里
        把持久代次加一并写入新Token的摘要。此后本Store的每次写入都核对库里的代次与摘要仍是这一份：
        之前的宿主即使还活着，它的写入也会以`action_runtime_fence_lost`被拒绝。
        退出`with`块时释放文件锁并清除内存里的Fence；库里的代次不回退。

        流程：
        1. 拒绝末端读取作用域内的调用与重复取得；
        2. 打开锁文件并非阻塞地取得独占锁；
        3. 在`BEGIN IMMEDIATE`事务里把代次加一并写入新Token的摘要，失败则回滚并释放锁；
        4. 把新Fence存入内存并交给`with`块；块结束（含异常）时清除Fence并关闭锁文件。

        Yields:
            本次取得的所有权，含代次与Token原文。

        Raises:
            KernelError: `action_runtime_open`本Store已持有所有权；
                `action_runtime_busy`另一个宿主正持有锁；
                `action_runtime_owner_unavailable`锁文件无法打开；
                `action_audit_store_corrupt`库里的代次元数据缺失。
        """

        require_store_write_allowed(self)
        if self._runtime_fence is not None:
            raise KernelError("action_runtime_open", "Action Runtime不能重复取得所有权")
        descriptor = self._open_runtime_lock()
        try:
            token = os.urandom(32).hex()
            acquired_at = utc_now()
            try:
                self._db.execute("BEGIN IMMEDIATE")
                row = self._db.execute(
                    "SELECT value FROM action_audit_metadata WHERE key = 'owner_generation'"
                ).fetchone()
                if row is None:
                    raise KernelError("action_audit_store_corrupt", "Action Owner代次缺失")
                generation = int(row[0]) + 1
                self._db.execute(
                    "UPDATE action_audit_metadata SET value = ? WHERE key = 'owner_generation'",
                    (str(generation),),
                )
                self._db.execute(
                    "UPDATE action_audit_metadata SET value = ? WHERE key = 'owner_token_sha256'",
                    (self._token_digest(token),),
                )
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise
            fence = ActionRuntimeFence(
                generation=generation,
                token=token,
                acquired_at=acquired_at,
            )
            self._runtime_fence = fence
            try:
                yield fence
            finally:
                if self._runtime_fence == fence:
                    self._runtime_fence = None
        finally:
            os.close(descriptor)

    @property
    def runtime_fence(self) -> ActionRuntimeFence | None:
        """当前持有的Fence的副本；未持有所有权时为None。"""
        fence = self._runtime_fence
        return fence.model_copy(deep=True) if fence is not None else None

    def _open_runtime_lock(self) -> int:
        """打开（必要时创建）锁文件并非阻塞地取得独占锁；描述符由调用方关闭，关闭即释放锁。

        锁文件权限为0o600；支持`O_NOFOLLOW`的平台上不跟随符号链接，防止锁文件被替换为指向别处的
        链接。空文件先写入1个字节并`fsync`；`acquire_exclusive_file_lock`锁定的是偏移0处的
        1个字节。

        Returns:
            已持有独占锁的文件描述符。

        Raises:
            KernelError: `action_runtime_busy`另一个进程持有锁；`action_runtime_owner_unavailable`
                锁文件无法打开、写入或加锁。两种情况下已打开的描述符都会先关闭。
        """
        path = Path(str(self._path) + ".runtime.lock")
        try:
            descriptor = os.open(
                path,
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
                os.fsync(descriptor)
            os.lseek(descriptor, 0, os.SEEK_SET)
            acquire_exclusive_file_lock(descriptor)
        except BlockingIOError as error:
            if "descriptor" in locals():
                os.close(descriptor)
            raise KernelError("action_runtime_busy", "Action Runtime已有活跃宿主") from error
        except OSError:
            if "descriptor" in locals():
                os.close(descriptor)
            raise KernelError(
                "action_runtime_owner_unavailable", "Action Runtime宿主锁不可用"
            ) from None
        return descriptor
