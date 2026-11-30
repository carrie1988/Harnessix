"""Workspace身份与租约：签发并校验绑定Workspace快照的执行租约。"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.sqlite_database import open_private_database, prepare_private_parent
from harnessix.tools.contracts import Revision
from harnessix.workspace.contracts import WorkspaceLease


class WorkspaceLeaseStore:
    """SQLite跨进程租约；副作用端口必须在每次提交前检查fencing token。

    每个Workspace在表里只有一行，记录当前持有者、fencing token与过期时间。token只增不减：
    租约易主，或过期、释放之后被重新取得时加一，旧持有者手里的租约从此不再是当前的。
    每次操作在返回前已提交并落盘。本对象持有一个SQLite连接，只在创建它的线程上使用，用完须
    `close`（或用作上下文管理器）；多个进程各开自己的Store指向同一个库文件。

    一行的状态与迁移：
    - 无记录 →（`acquire`）持有：签发token 1；
    - 持有（持有者非空且未过期）→（同一持有者`acquire`或`renew`）持有：token不变，延长有效期；
    - 持有 →（他人`acquire`）拒绝，状态不变：防止两个宿主同时在同一Workspace上产生副作用；
    - 持有 →（时间到达`expires_at`）过期；持有 →（`release`）已释放：持有者清空、过期时间置 0；
    - 过期或已释放 →（任何人`acquire`）持有：token加一，旧租约的`assert_current`与`renew`从此失败。
    """

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        """打开（必要时创建）租约库并建表；父目录在POSIX上收为0700。

        Args:
            path: 租约库文件路径。
            clock: 返回当前Unix时间（秒）的时钟；各进程必须使用可比的时钟，缺省是系统时间。
        """
        self._path = Path(path)
        self._clock = clock
        self._closed = False
        prepare_private_parent(self._path)
        # 本库只有一张表、没有外键；保持原有的连接设置。
        self._db = open_private_database(self._path, foreign_keys=False)
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS workspace_leases (
                workspace_id TEXT PRIMARY KEY,
                owner_id TEXT,
                fencing_token INTEGER NOT NULL,
                expires_at REAL NOT NULL,
                updated_at REAL NOT NULL
            ) STRICT
            """
        )

    def acquire(
        self, workspace_id: Revision, owner_id: str, *, ttl_seconds: float
    ) -> WorkspaceLease:
        """为`owner_id`取得Workspace的租约，有效期从现在起`ttl_seconds`秒。

        在一个`BEGIN IMMEDIATE`事务内判定：Workspace没有记录时签发token 1；
        同一持有者在有效期内再次取得时沿用原token并延长有效期；他人持有且未过期时拒绝；
        租约已过期或已释放时token加一后签发。延长有效期会改变过期时间，
        此前拿到的租约对象不再通过`assert_current`，应改用本次返回的。`BEGIN IMMEDIATE`
        在读取前就取得写锁，两个进程不会都读到“空闲”再各自签发。

        Args:
            workspace_id: Workspace标识，64位小写十六进制。
            owner_id: 持有者标识，1到128个字符。
            ttl_seconds: 有效期，大于0且不超过3600秒。

        Returns:
            新签发或延长后的租约，`expires_at`是当前时钟加`ttl_seconds`。

        Raises:
            KernelError: `workspace_lease_invalid`（参数不合规）、`workspace_busy`
                （他人持有且未过期）。事务内的任何异常都先回滚再原样抛出。
            sqlite3.Error: 数据库操作失败（含等待写锁超时）。
        """
        self._validate(workspace_id, owner_id, ttl_seconds)
        # 本次判定所用的当前时刻（Unix时间，秒）；过期判断与新的过期时刻都基于它。
        now = self._clock()
        expires = now + ttl_seconds
        try:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT owner_id, fencing_token, expires_at FROM workspace_leases "
                "WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            if row is None:
                token = 1
                self._db.execute(
                    "INSERT INTO workspace_leases VALUES (?, ?, ?, ?, ?)",
                    (workspace_id, owner_id, token, expires, now),
                )
            else:
                current_owner, current_token, current_expiry = row
                if current_owner == owner_id and current_expiry > now:
                    token = int(current_token)
                elif current_owner is not None and current_expiry > now:
                    raise KernelError("workspace_busy", "Workspace由其他宿主持有")
                else:
                    token = int(current_token) + 1
                self._db.execute(
                    "UPDATE workspace_leases SET owner_id = ?, fencing_token = ?, "
                    "expires_at = ?, updated_at = ? WHERE workspace_id = ?",
                    (owner_id, token, expires, now, workspace_id),
                )
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        return WorkspaceLease(
            workspace_id=workspace_id,
            owner_id=owner_id,
            fencing_token=token,
            expires_at=expires,
        )

    def renew(self, lease: WorkspaceLease, *, ttl_seconds: float) -> WorkspaceLease:
        """延长一份仍然有效的租约，返回带新过期时间的租约；token不变。

        只有持有者与token都与库中一致且尚未过期时才成功。续期之后，
        传入的旧租约对象不再通过`assert_current`，调用方必须改用返回值。条件写在同一条`UPDATE`里，
        判定与更新是原子的。

        Args:
            lease: 要续期的租约。
            ttl_seconds: 新的有效期，从现在起计算，大于 0 且不超过 3600 秒。

        Returns:
            `expires_at`更新为当前时钟加`ttl_seconds`的租约副本。

        Raises:
            KernelError: `workspace_lease_invalid`、`workspace_lease_lost`（已过期、
                已释放或已易主）。
        """
        self._validate(lease.workspace_id, lease.owner_id, ttl_seconds)
        now = self._clock()
        expires = now + ttl_seconds
        cursor = self._db.execute(
            "UPDATE workspace_leases SET expires_at = ?, updated_at = ? "
            "WHERE workspace_id = ? AND owner_id = ? AND fencing_token = ? "
            "AND expires_at > ?",
            (
                expires,
                now,
                lease.workspace_id,
                lease.owner_id,
                lease.fencing_token,
                now,
            ),
        )
        if cursor.rowcount != 1:
            raise KernelError("workspace_lease_lost", "Workspace租约已失效")
        return lease.model_copy(update={"expires_at": expires})

    def assert_current(self, lease: WorkspaceLease) -> None:
        """确认`lease`此刻仍是该Workspace的当前租约；提交任何副作用之前调用。

        要求库中的持有者、token与过期时间和`lease`完全相同，且尚未过期。它只是一次读取：
        检查与随后的副作用之间没有锁，仍可能有窗口，持有者应留出余量并在长操作中续期。

        Args:
            lease: 持有者手里的租约。

        Raises:
            KernelError: `workspace_lease_lost`。
        """
        now = self._clock()
        row = self._db.execute(
            "SELECT owner_id, fencing_token, expires_at FROM workspace_leases "
            "WHERE workspace_id = ?",
            (lease.workspace_id,),
        ).fetchone()
        if (
            row != (lease.owner_id, lease.fencing_token, lease.expires_at)
            or lease.expires_at <= now
        ):
            raise KernelError("workspace_lease_lost", "Workspace fencing token不再有效")

    def release(self, lease: WorkspaceLease) -> None:
        """释放租约：清空持有者并使其立即过期，保留token，下一次取得时token加一。

        只按持有者与token匹配，租约已过期也可以释放。

        Args:
            lease: 要释放的租约。

        Raises:
            KernelError: `workspace_lease_lost`——该Workspace的租约已被别的持有者或更新的token取代。
        """
        now = self._clock()
        cursor = self._db.execute(
            "UPDATE workspace_leases SET owner_id = NULL, expires_at = 0, updated_at = ? "
            "WHERE workspace_id = ? AND owner_id = ? AND fencing_token = ?",
            (now, lease.workspace_id, lease.owner_id, lease.fencing_token),
        )
        if cursor.rowcount != 1:
            raise KernelError("workspace_lease_lost", "Workspace租约已被替换")

    @staticmethod
    def _validate(workspace_id: str, owner_id: str, ttl_seconds: float) -> None:
        """参数的类型与取值范围不合规时按`workspace_lease_invalid`失败。

        Args:
            workspace_id: 必须是 64 位小写十六进制字符串。
            owner_id: 必须是 1 到 128 个字符的字符串。
            ttl_seconds: 类型必须恰好是`int`或`float`（布尔值与其他子类都不接受），有限，大于
                0 且不超过 3600。

        Raises:
            KernelError: `workspace_lease_invalid`，任一项不合规。
        """
        if (
            type(workspace_id) is not str
            or type(owner_id) is not str
            or type(ttl_seconds) not in {int, float}
            or len(workspace_id) != 64
            or any(character not in "0123456789abcdef" for character in workspace_id)
            or not owner_id
            or len(owner_id) > 128
            or not math.isfinite(ttl_seconds)
            or not 0 < ttl_seconds <= 3600
        ):
            raise KernelError("workspace_lease_invalid", "Workspace租约参数无效")

    def close(self) -> None:
        """关闭连接；可重复调用。不释放任何租约，未释放的租约到期后自然失效。"""
        if not self._closed:
            self._db.close()
            self._closed = True

    def __enter__(self) -> WorkspaceLeaseStore:
        """进入上下文，返回本对象。

        Returns:
            本对象。
        """
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文时关闭连接，不释放租约；不吞掉块内抛出的异常。

        Args:
            *_: 上下文管理协议传入的异常类型、异常与回溯，不使用。
        """
        self.close()
