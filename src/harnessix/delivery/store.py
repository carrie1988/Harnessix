"""Workspace事务账本：SQLite里的事务当前记录与只增事件，加一个按内容寻址的私有Blob目录（CAS）。

`<root>/transactions.db`有两张表：`workspace_transactions`每笔事务一行当前记录，
`workspace_transaction_events`每次状态变化追加一行；两者在同一SQL事务里写入。
`<root>/blobs/<sha256>`保存文件的前后像、计划正文与父目录历史，文件名就是内容摘要，
写入后不再改动；本模块不删除Blob。

本Store只管“记录了什么”：状态迁移是否合法、记录有没有被并发覆盖、读回的记录与Blob是否自洽。
它不碰工作区文件，发布与核对在`filesystem.py`。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from collections.abc import Callable
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import ValidationError

from harnessix.delivery.contracts import (
    MAX_TRANSACTION_FILE_BYTES,
    TransactionState,
    WorkspaceTransactionRecord,
    new_transaction_record,
)
from harnessix.delivery.planner import PreparedWorkspaceTransaction
from harnessix.delivery.preserved_mode_contracts import preserves_file_modes
from harnessix.delivery.workspace_cas_io import confirm_blob_durable, read_blob_body
from harnessix.delivery.workspace_record_codec import (
    DecodedWorkspaceRecord,
    decode_workspace_record,
    encode_workspace_record,
    validate_workspace_record,
)
from harnessix.delivery.workspace_store_schema import (
    admit_workspace_record_preserved_modes,
    admit_workspace_record_v2,
    check_workspace_store_schema,
    initialize_workspace_store,
)
from harnessix.delivery.workspace_v2_contracts import WorkspaceTransactionRecordV2
from harnessix.domain.errors import KernelError
from harnessix.sqlite_database import open_private_database, readonly_database
from harnessix.workspace.blob_read_control import BlobErrorMarker
from harnessix.workspace.native_observation_io import UpstreamCheckpointError
from harnessix.workspace.snapshot_ports import (
    WorkspacePureProgressFactory,
    observed_workspace_pure_progress,
)
from harnessix.workspace.terminal_read_control import (
    require_store_write_allowed,
    run_store_read_checkpoint,
)

# 事务记录的状态机：键是当前状态，值是允许的下一状态。`published`、`diverged`、`unknown`是终态；
# `publishing`可以迁到自身，每确认一个成员推进一次游标。迁移的触发方（`filesystem.py`）：
# - `prepared`→`publishing`：发布开始，来源快照复核通过。
# - `publishing`→`publishing`：一个成员写入并观察到后像，游标加1。
# - `publishing`/`interrupted`→`published`：最后一个成员确认，或核对发现全部成员已是后像。
# - `publishing`→`interrupted`：核对发现前若干个成员已是后像、其余是前像。
# - `interrupted`→`publishing`：从游标处继续发布。
# - 任一非终态→`diverged`：磁盘与成员的前后像都对不上，或已写成员不是计划顺序的前缀，
#   或`prepared`的事务被发现已全部是后像（`delivery_unowned_effect`）。
# - `publishing`→`unknown`：成员写完却观察不到后像（`delivery_effect_unknown`）。
# 表里另外允许的`prepared`→`unknown`与`interrupted`→`unknown`在`filesystem.py`里没有触发方。
_TRANSITIONS: dict[TransactionState, frozenset[TransactionState]] = {
    "prepared": frozenset({"publishing", "diverged", "unknown"}),
    "publishing": frozenset({"publishing", "interrupted", "published", "diverged", "unknown"}),
    "interrupted": frozenset({"publishing", "published", "diverged", "unknown"}),
    "published": frozenset(),
    "diverged": frozenset(),
    "unknown": frozenset(),
}


def _is_direct_successor(
    before: WorkspaceTransactionRecord, after: WorkspaceTransactionRecord
) -> bool:
    """判断`after`是否是`before`的直接后继记录。

    条件全部成立才是：同一事务ID与同一计划；序号正好加1；状态迁移在`_TRANSITIONS`里；
    游标不回退。

    这一检查防止调用方借`transition`改写计划、跳过序号、从终态迁出或让游标后退，
    从而把已确认的成员当作未发布。

    Args:
        before: 当前记录（CAS的旧值）。
        after: 拟写入的新记录。

    Returns:
        全部条件成立时为`True`。
    """
    return (
        after.transaction_id == before.transaction_id
        and after.plan == before.plan
        and after.sequence == before.sequence + 1
        and after.state in _TRANSITIONS[before.state]
        and after.cursor >= before.cursor
    )


class SQLiteWorkspaceTransactionStore:
    """私有CAS与append-only事务账本；文件正文不进入公开Plan。

    一个实例持有一个SQLite连接，由创建者关闭（支持`with`），只能在创建它的线程里使用。
    多个进程可以同时打开同一个账本：写入由`BEGIN IMMEDIATE`串行化，`transition`以序号和原记录
    正文做CAS，同一笔事务不会被两个持有者各自推进。
    """

    def __init__(
        self,
        root: str | Path,
        *,
        read_only: bool = False,
        checkpoint: Callable[[], None] | None = None,
    ) -> None:
        """打开（必要时创建）`root`下的事务账本与Blob目录。

        Args:
            root: 账本目录。读写模式下会创建，并要求它是当前用户私有的真实目录
                （POSIX上权限0700）。
            read_only: 只读打开已有的账本，不创建、不迁移；写入一律拒绝。
            checkpoint: 读写Blob与解码记录期间调用的取消与期限检查。

        Raises:
            KernelError: `delivery_store_invalid`目录不是私有的真实目录；
                `delivery_store_version`存储版本不受支持。
            sqlite3.Error: 数据库无法打开。
        """
        self._root = Path(root)
        self._closed = False
        self._read_only = read_only
        self._checkpoint = checkpoint
        self._blobs = self._root / "blobs"
        self._path = self._root / "transactions.db"
        if read_only:
            self._db = readonly_database(self._path)
            try:
                check_workspace_store_schema(self._db)
            except BaseException:
                self._db.close()
                self._closed = True
                raise
            return
        _prepare_directory(self._root)
        _prepare_directory(self._blobs)
        self._db = open_private_database(self._path)
        try:
            initialize_workspace_store(self._db)
        except BaseException:
            self._db.close()
            self._closed = True
            raise

    def save(self, prepared: PreparedWorkspaceTransaction) -> WorkspaceTransactionRecord:
        """保存一笔新规划的事务：先把全部Blob写入CAS，再写入`prepared`记录与首条事件。

        按`request_id`幂等：同一请求以同一份计划重复保存返回已有记录（可能已不是`prepared`）；
        同一请求或同一事务ID绑定了不同计划时拒绝。Blob先于记录落盘，中途失败只会留下无人引用的
        Blob，不会留下引用不到Blob的记录。

        流程：
        1. 拒绝只读或已关闭的账本，执行一次检查点。
        2. 按摘要排序逐个写入Blob（`_put_blob`）；失败时已写入的Blob保留，没有记录。
        3. 按`request_id`查已有记录：同一事务ID与同一计划时返回它，否则抛出
           `delivery_request_conflict`。
        4. 编码记录（计划正文写入CAS并确认落盘，见`encode_workspace_record`）。
        5. 在`BEGIN IMMEDIATE`事务里：必要时升级存储版本（`_admit`）；同一事务ID不存在时插入当前行
           与序号0的事件，已存在且各列完全相同时不再写入，不同则抛出`delivery_transaction_conflict`；
           提交前再执行一次检查点。任何失败都回滚这个SQL事务，Blob保留。

        Args:
            prepared: 规划器返回的事务（计划与内存中的Blob；第2代规划器的Blob已写入Store）。

        Returns:
            新保存的`prepared`记录（序号0、游标0），或重复请求时已有的当前记录。

        Raises:
            KernelError: `delivery_request_conflict`该请求已绑定其他计划；
                `delivery_transaction_conflict`该事务ID已绑定其他计划；
                `delivery_blob_invalid`、`delivery_blob_conflict`Blob与摘要不符，或同摘要已有
                不同内容；`delivery_storage_unavailable`Blob写入失败；
                `delivery_record_invalid`记录不合合同；
                `delivery_store_read_only`、`delivery_store_closed`；
                `terminal_read_write_denied`处于同步末端读取作用域内。
        """
        # 第1–2步：写入许可，然后先落盘全部Blob。
        self._require_writable()
        self._check()
        for digest, body in sorted(prepared.blobs.items()):
            self._put_blob(digest, body)
        record = new_transaction_record(prepared.plan)
        # 第3步：按请求ID幂等。
        existing = self.lookup(record.plan.request_id)
        if existing is not None:
            if existing.transaction_id != record.transaction_id or existing.plan != record.plan:
                raise KernelError("delivery_request_conflict", "Workspace事务请求已绑定其他计划")
            return existing
        # 第4步：编码，计划Blob在此确认落盘。
        payload = self._encode(record)
        # 第5步：单个SQL事务内插入当前行与首条事件。
        try:
            self._db.execute("BEGIN IMMEDIATE")
            self._admit(record)
            current = self._db.execute(
                "SELECT request_id, plan_fingerprint, state, sequence, payload "
                "FROM workspace_transactions WHERE transaction_id=?",
                (str(record.transaction_id),),
            ).fetchone()
            expected = (
                record.plan.request_id,
                record.plan.fingerprint,
                record.state,
                record.sequence,
                payload,
            )
            if current is None:
                self._db.execute(
                    "INSERT INTO workspace_transactions VALUES (?,?,?,?,?,?)",
                    (str(record.transaction_id), *expected),
                )
                self._db.execute(
                    "INSERT INTO workspace_transaction_events VALUES (?,?,?,?)",
                    (str(record.transaction_id), record.sequence, record.state, payload),
                )
            elif current != expected:
                raise KernelError("delivery_transaction_conflict", "事务身份已绑定其他计划")
            self._check()
            self._db.execute("COMMIT")
        except sqlite3.IntegrityError:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise KernelError("delivery_request_conflict", "Workspace事务请求冲突") from None
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        return record

    def transition(
        self, current: WorkspaceTransactionRecord, updated: WorkspaceTransactionRecord
    ) -> None:
        """把事务从`current`推进到`updated`并追加一条事件；两者在同一SQL事务里提交。

        `updated`须是`current`的直接后继：同一事务与计划，序号加一，状态迁移在`_TRANSITIONS`里，
        游标不回退。库里的当前记录须仍等于`current`（CAS）；已被别的持有者推进时拒绝，
        调用方应重新`load`后再决定。

        流程：
        1. 拒绝只读或已关闭的账本；按精确代际重新校验两条记录；检查直接后继关系。
        2. 编码`updated`（计划Blob已存在时重新确认落盘）。
        3. 在`BEGIN IMMEDIATE`事务里：必要时升级存储版本；确认库里的当前行仍是`current`；
           以“序号与原JSON文本都相同”为条件更新当前行，并追加事件；提交前执行检查点。
        任何失败都回滚这个SQL事务，库里的记录保持`current`。

        Args:
            current: 调用方读到的当前记录。
            updated: 拟写入的直接后继记录。

        Raises:
            KernelError: `delivery_transition_invalid`不是合法的后继记录；
                `delivery_transaction_stale`库里的记录已不是`current`；
                `delivery_record_invalid`记录不合合同；
                `delivery_store_read_only`、`delivery_store_closed`。
        """
        self._require_writable()
        self._check()
        before = self._validate(current)
        after = self._validate(updated)
        if not _is_direct_successor(before, after):
            raise KernelError("delivery_transition_invalid", "Workspace事务状态迁移无效")
        payload = self._encode(after)
        try:
            self._db.execute("BEGIN IMMEDIATE")
            self._admit(after)
            stored_payload = self._require_current_record(before)
            self._db.execute(
                "UPDATE workspace_transactions SET state=?, sequence=?, payload=? "
                "WHERE transaction_id=? AND sequence=? AND payload=?",
                (
                    after.state,
                    after.sequence,
                    payload,
                    str(after.transaction_id),
                    before.sequence,
                    stored_payload,
                ),
            )
            self._db.execute(
                "INSERT INTO workspace_transaction_events VALUES (?,?,?,?)",
                (str(after.transaction_id), after.sequence, after.state, payload),
            )
            self._check()
            self._db.execute("COMMIT")
        except sqlite3.IntegrityError:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise KernelError("delivery_transaction_stale", "Workspace事务事件序号冲突") from None
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def _require_current_record(self, expected: WorkspaceTransactionRecord) -> str:
        """在调用方的事务里确认库里的当前记录仍是`expected`，返回它存储的JSON。

        比较状态与序号两列，并把存储的JSON解码后与`expected`整体比较。
        返回的原JSON文本用作UPDATE的条件：按实际存储的字符串比较，旧格式的行不会被重新编码后
        误判为不同。

        Args:
            expected: 调用方认为的当前记录。

        Returns:
            库里当前行存储的JSON文本。

        Raises:
            KernelError: `delivery_transaction_stale`，记录不存在或已被别的持有者推进；
                解码失败的错误见`decode_payload`。
        """
        stored = self._db.execute(
            "SELECT state, sequence, payload FROM workspace_transactions WHERE transaction_id=?",
            (str(expected.transaction_id),),
        ).fetchone()
        if (
            stored is None
            or stored[:2] != (expected.state, expected.sequence)
            or self.decode_payload(stored[2]).record != expected
        ):
            raise KernelError("delivery_transaction_stale", "Workspace事务已由其他owner推进")
        stored_payload: str = stored[2]
        return stored_payload

    def load(
        self,
        transaction_id: UUID,
        *,
        checkpoint: Callable[[], None] | None = None,
        pure_progress: WorkspacePureProgressFactory | None = None,
    ) -> WorkspaceTransactionRecord:
        """按事务ID读取当前记录，并核对它与索引列、最新事件及事件条数一致。

        Args:
            transaction_id: 事务ID。
            checkpoint: 读取期间调用的取消与期限检查。
            pure_progress: 解码父目录历史时纯计算阶段使用的进度检查点工厂；`None`表示不使用。

        Returns:
            完整校验过的当前记录（实际代际的记录类型）。

        Raises:
            KernelError: `delivery_transaction_not_found`事务不存在；
                `delivery_store_corrupt`记录、它引用的Blob或事件链损坏。
        """
        if checkpoint is not None:
            checkpoint()
        row = self._db.execute(
            "SELECT transaction_id, request_id, plan_fingerprint, state, sequence, payload "
            "FROM workspace_transactions WHERE transaction_id=?",
            (str(transaction_id),),
        ).fetchone()
        if row is None:
            raise KernelError("delivery_transaction_not_found", "Workspace事务不存在")
        if pure_progress is None:
            return self._decode(row, checkpoint=checkpoint)
        return self._decode(row, checkpoint=checkpoint, pure_progress=pure_progress)

    def lookup(self, request_id: str) -> WorkspaceTransactionRecord | None:
        """按`request_id`读取事务的当前记录，没有时返回None；核对与`load`相同。

        Args:
            request_id: 事务的幂等请求ID。

        Returns:
            当前记录；该请求ID没有事务时为`None`。

        Raises:
            KernelError: `delivery_store_corrupt`记录、它引用的Blob或事件链损坏。
        """
        row = self._db.execute(
            "SELECT transaction_id, request_id, plan_fingerprint, state, sequence, payload "
            "FROM workspace_transactions WHERE request_id=?",
            (request_id,),
        ).fetchone()
        return None if row is None else self._decode(row)

    def blob(self, digest: str, *, checkpoint: Callable[[], None] | None = None) -> bytes:
        """完整回读；显式操作检查点仅以原控制标记传播，不改变共享回调。

        按摘要从CAS读出一个Blob并核对内容摘要。读取前后各执行一次检查点；给了`checkpoint`时，
        检查点抛出的异常以`UpstreamCheckpointError`包装后抛出。

        Args:
            digest: 64位小写十六进制的SHA-256。
            checkpoint: 本次读取额外的取消与期限检查；`None`时只执行构造时的检查。

        Returns:
            Blob的完整正文。

        Raises:
            KernelError: `delivery_blob_invalid`摘要格式不合法；
                `delivery_blob_corrupt`Blob缺失、不是私有普通文件，或内容与摘要不符。
        """
        check = _blob_checkpoint(self._check, checkpoint)
        return _read_checked_blob(digest, self._read_blob, check)

    def controlled_blob(self, digest: str, mark_error: BlobErrorMarker) -> bytes:
        """按摘要完整回读一个Blob；检查点抛出的异常经`mark_error`包装后抛出。

        供需要区分“内容损坏”与“读取被取消或超时”的调用方使用：只有检查点的异常被标记，
        Blob损坏仍是`delivery_blob_corrupt`。

        Args:
            digest: 64位小写十六进制的SHA-256。
            mark_error: 把检查点抛出的异常包装成带来源标记的`UpstreamCheckpointError`。

        Returns:
            Blob的完整正文。

        Raises:
            KernelError: `delivery_blob_invalid`摘要格式不合法；`delivery_blob_corrupt`Blob
                缺失或损坏。
            UpstreamCheckpointError: 检查点抛出的异常经`mark_error`包装后的结果。
        """
        check = _blob_checkpoint(self._check, None, mark_error=mark_error)
        return _read_checked_blob(digest, self._read_blob, check)

    def _read_blob(self, digest: str) -> bytes:
        """共用原CAS严格IO；Plan元数据读取不触发文件镜像端口。

        不执行检查点；编解码层经它读取计划与父目录历史Blob。

        Args:
            digest: Blob摘要。

        Returns:
            Blob的完整正文。

        Raises:
            KernelError: `delivery_blob_invalid`摘要格式不合法；`delivery_blob_corrupt`见
                `read_blob_body`。
        """
        if not _valid_digest(digest):
            raise KernelError("delivery_blob_invalid", "Workspace事务Blob摘要无效")
        return read_blob_body(self._blobs / digest, digest)

    def decode_payload(
        self,
        payload: str,
        *,
        checkpoint: Callable[[], None] | None = None,
        pure_progress: WorkspacePureProgressFactory | None = None,
    ) -> DecodedWorkspaceRecord:
        """完整读取当前行或历史物理记录；校验引用不授予执行、迁移或补签权。

        当前行（`load`）与状态备份读取历史事件共用这里。

        Args:
            payload: 账本行或事件行里存储的JSON文本。
            checkpoint: 解码期间额外的取消与期限检查；`None`时只执行构造时的检查。
            pure_progress: 解码父目录历史时纯计算阶段的进度检查点工厂；`None`表示不使用。

        Returns:
            领域记录与解码时实际验证过的物理引用，见`decode_workspace_record`。

        Raises:
            KernelError: `delivery_store_corrupt`，见`decode_workspace_record`。
        """

        def check() -> None:
            """先执行构造时的检查，再执行本次调用的检查。"""
            self._check()
            if checkpoint is not None:
                checkpoint()

        if pure_progress is None:
            return decode_workspace_record(payload, self._read_blob, checkpoint=check)
        return decode_workspace_record(
            payload,
            self._read_blob,
            checkpoint=check,
            pure_progress=observed_workspace_pure_progress(pure_progress, self._check),
        )

    def _encode(self, record: WorkspaceTransactionRecord) -> str:
        """把领域记录编码为账本行的JSON文本，计划与父目录历史Blob经`put_blob`确认落盘。

        Args:
            record: 要保存的领域记录。

        Returns:
            要写进`payload`列的JSON文本。

        Raises:
            KernelError: 见`encode_workspace_record`。
        """
        return encode_workspace_record(
            record, self.put_blob, read_blob=self._read_blob, checkpoint=self._checkpoint
        )

    def _admit(self, record: WorkspaceTransactionRecord) -> None:
        """在当前SQL事务里按记录代际升级存储版本：保留权限代际升到4，带父目录历史的升到3。

        升级随本次记录一起提交或回滚；只认识较低版本的程序随后打开这个账本时拒绝，而不是误读新记录。

        Args:
            record: 本次要写入的记录。

        Raises:
            KernelError: `delivery_store_version`当前存储版本不受支持。
            RuntimeError: 不在SQL事务里调用（编程错误）。
        """
        if preserves_file_modes(record.plan):
            admit_workspace_record_preserved_modes(self._db)
        elif isinstance(record, WorkspaceTransactionRecordV2):
            admit_workspace_record_v2(self._db)

    def _check(self) -> None:
        """执行构造时的检查点；处于同步末端读取作用域时改为执行该作用域的检查。

        检查点抛出的任何异常原样传出；构造时没有给检查点且不在作用域内时什么也不做。
        """
        run_store_read_checkpoint(self, self._checkpoint)

    def _require_writable(self) -> None:
        """只读权限在文件副作用与输入解析之前检查，不只依赖 SQLite 拒绝。

        Blob写入发生在SQL之前，只靠SQLite的只读连接拒绝会让只读账本先写出Blob文件，所以每个
        写入口第一步调用这里。

        Raises:
            KernelError: `terminal_read_write_denied`处于同步末端读取作用域；
                `delivery_store_read_only`只读打开；`delivery_store_closed`已关闭。
        """
        require_store_write_allowed(self)
        if self._read_only:
            raise KernelError("delivery_store_read_only", "Workspace事务只读账本不接受写入")
        if self._closed:
            raise KernelError("delivery_store_closed", "Workspace事务账本已关闭")

    def put_blob(
        self, digest: str, body: bytes, *, checkpoint: Callable[[], None] | None = None
    ) -> None:
        """原 CAS 耐久写；显式检查点保留控制标记，默认仍解包为原异常。

        写入一个Blob并确认落盘：同摘要已存在且内容相同时不重写；随后刷盘并完整回读核对。
        给了`checkpoint`时，检查点抛出的异常以`UpstreamCheckpointError`包装后抛出，调用方借此
        区分取消与存储故障。

        流程：
        1. 拒绝只读或已关闭的账本，执行检查点。
        2. 写入（或确认已有相同内容的）Blob（`_write_blob_body`）。
        3. 无论是新写入还是已存在，都再`fsync`文件与CAS目录并完整回读比较
           （`confirm_blob_durable`）：已有的Blob可能是另一个进程写入后尚未落盘的。
        4. 再执行一次检查点。

        Args:
            digest: 正文的SHA-256（64位小写十六进制）。
            body: 完整正文，不超过`MAX_TRANSACTION_FILE_BYTES`（8 MiB）。
            checkpoint: 本次写入额外的取消与期限检查；`None`时只执行构造时的检查，
                检查点异常不包装。

        Raises:
            KernelError: `delivery_blob_invalid`正文与摘要不符，或超过单个Blob的上限；
                `delivery_blob_conflict`同摘要已有不同内容；
                `delivery_storage_unavailable`写入或耐久确认失败；
                `delivery_store_read_only`、`delivery_store_closed`。
        """
        self._require_writable()
        check = _blob_checkpoint(self._check, checkpoint)
        check()
        if checkpoint is None:
            self._put_blob(digest, body)
        else:
            self._put_blob(digest, body, checkpoint=checkpoint)
        read = (
            (lambda: _controlled_io(lambda: self.blob(digest)))
            if checkpoint is None
            else (lambda: self.blob(digest, checkpoint=checkpoint))
        )
        try:
            confirm_blob_durable(
                self._blobs / digest,
                body,
                read,
                _fsync_directory,
            )
        except UpstreamCheckpointError as error:
            if checkpoint is not None:
                raise
            raise error.error from None
        check()

    def _put_blob(
        self, digest: str, body: bytes, *, checkpoint: Callable[[], None] | None = None
    ) -> None:
        """写入一个Blob（`_write_blob_body`），不做`put_blob`第3步的耐久复核。

        `save`用它写入规划器交来的Blob：新写入的Blob在`_write_blob_body`里已刷盘并回读。

        Args:
            digest: 正文的SHA-256。
            body: 完整正文。
            checkpoint: 额外的取消与期限检查；`None`时只执行构造时的检查。

        Raises:
            KernelError: 见`_write_blob_body`与`_require_writable`。
        """
        self._require_writable()
        read = (
            self.blob
            if checkpoint is None
            else lambda digest: self.blob(digest, checkpoint=checkpoint)
        )
        _write_blob_body(self._blobs, digest, body, read, _blob_checkpoint(self._check, checkpoint))

    def _decode(
        self,
        row: tuple[object, ...],
        *,
        checkpoint: Callable[[], None] | None = None,
        pure_progress: WorkspacePureProgressFactory | None = None,
    ) -> WorkspaceTransactionRecord:
        """解码一行当前记录，并核对索引列、同序号的事件与事件条数（应为序号加一）同记录一致。

        这些冗余核对能发现索引列被改、最新事件缺失或被改、事件被删的常见损坏；事件没有前序哈希，
        所以不能防止同一用户有意篡改整条链。

        Args:
            row: `(transaction_id, request_id, plan_fingerprint, state, sequence, payload)`。
            checkpoint: 解码期间的取消与期限检查。
            pure_progress: 解码父目录历史时纯计算阶段的进度检查点工厂；`None`表示不使用。

        Returns:
            完整校验过的记录。

        Raises:
            KernelError: `delivery_store_corrupt`，任一核对不成立或记录无法解码。
        """
        if not isinstance(row[5], str):
            raise KernelError("delivery_store_corrupt", "Workspace事务账本损坏")
        record = (
            self.decode_payload(row[5], checkpoint=checkpoint)
            if pure_progress is None
            else self.decode_payload(row[5], checkpoint=checkpoint, pure_progress=pure_progress)
        ).record
        try:
            if row[:5] != (
                str(record.transaction_id),
                record.plan.request_id,
                record.plan.fingerprint,
                record.state,
                record.sequence,
            ):
                raise ValueError
            event = self._db.execute(
                "SELECT state, payload FROM workspace_transaction_events "
                "WHERE transaction_id=? AND sequence=?",
                (str(record.transaction_id), record.sequence),
            ).fetchone()
            count = self._db.execute(
                "SELECT count(*) FROM workspace_transaction_events WHERE transaction_id=?",
                (str(record.transaction_id),),
            ).fetchone()
            if event != (record.state, row[5]) or count != (record.sequence + 1,):
                raise ValueError
            return record
        except (ValidationError, ValueError, TypeError):
            raise KernelError("delivery_store_corrupt", "Workspace事务账本损坏") from None

    @staticmethod
    def _validate(record: WorkspaceTransactionRecord) -> WorkspaceTransactionRecord:
        """按记录的实际代际重新完整校验，见`validate_workspace_record`。

        Args:
            record: 调用方传入的记录。

        Returns:
            重新校验得到的同代际记录。

        Raises:
            KernelError: `delivery_record_invalid`，记录不合其代际的合同。
        """
        return validate_workspace_record(record)

    def close(self) -> None:
        """关闭数据库连接；可重复调用。"""
        if not self._closed:
            self._db.close()
            self._closed = True

    def __enter__(self) -> SQLiteWorkspaceTransactionStore:
        """返回自身，供`with`语句使用。"""
        return self

    def __exit__(self, *_: object) -> None:
        """离开`with`块时关闭连接；不吞掉异常。"""
        self.close()


def _read_checked_blob(
    digest: str, read: Callable[[str], bytes], check: Callable[[], None]
) -> bytes:
    """共用原读前／物理完整读取／读后顺序；不合并或新增检查点。

    Args:
        digest: Blob摘要。
        read: 物理读取函数。
        check: 读取前后各调用一次的检查点。

    Returns:
        Blob的完整正文。
    """
    check()
    body = read(digest)
    check()
    return body


def _blob_checkpoint(
    original: Callable[[], None],
    checkpoint: Callable[[], None] | None,
    *,
    mark_error: BlobErrorMarker | None = None,
) -> Callable[[], None]:
    """显式操作先消费原回调再消费调用方；仅实际检查点异常标为控制信号。

    Args:
        original: Store构造时的检查（`_check`）。
        checkpoint: 本次操作额外的检查；`None`表示没有。
        mark_error: 包装异常的函数；`None`时使用`UpstreamCheckpointError`。

    Returns:
        `checkpoint`与`mark_error`都为`None`时原样返回`original`（异常不包装）；否则返回组合
        检查：依次调用`original`与`checkpoint`，任一抛出的异常都被包装后抛出。
    """
    if checkpoint is None and mark_error is None:
        return original

    def check() -> None:
        """依次执行两个检查，把抛出的异常包装为控制信号。"""
        try:
            original()
            if checkpoint is not None:
                checkpoint()
        except BaseException as error:
            raise (mark_error or UpstreamCheckpointError)(error) from None

    return check


def _controlled_io[T](operation: Callable[[], T]) -> T:
    """执行一次操作，把它抛出的异常包装成`UpstreamCheckpointError`，以穿过外层的OSError转换。

    `UpstreamCheckpointError`继承`BaseException`，不会被外层`except OSError`或`except KernelError`
    捕获，外层在最后一层解包还原原异常。

    Args:
        operation: 要执行的无参操作。

    Returns:
        操作的返回值。

    Raises:
        UpstreamCheckpointError: 操作抛出任何异常时，包装后抛出。
    """
    try:
        return operation()
    except BaseException as error:
        raise UpstreamCheckpointError(error) from None


def _write_blob_body(
    blobs: Path,
    digest: str,
    body: bytes,
    read_blob: Callable[[str], bytes],
    checkpoint: Callable[[], None],
) -> None:
    """原 CAS 写入算法及限额不变；控制异常穿过文件错误转换边界。

    步骤：
    1. 摘要格式合法、正文是不超过单文件上限的bytes且摘要相符，否则抛出`delivery_blob_invalid`。
    2. 同名Blob已存在时只回读比较：相同则直接返回（写入幂等），不同则抛出
       `delivery_blob_conflict`。
    3. 以`O_EXCL`与0600权限新建同目录的临时文件，分块写完正文并刷盘（`_write_body`）。
    4. 用`os.replace`原子改名为摘要文件名，刷CAS目录项，再回读确认内容相同。

    第3、4步的`OSError`转换为`delivery_storage_unavailable`；检查点与回读端口抛出的异常原样传出。
    临时文件只在本次`O_EXCL`创建成功后才删除，不会删掉同名的别人的文件。

    Args:
        blobs: CAS目录。
        digest: 正文的SHA-256。
        body: 完整正文。
        read_blob: 按摘要回读Blob的函数，用于第2步比较与第4步确认。
        checkpoint: 写入每块之前与刷盘之前调用的检查点。

    Raises:
        KernelError: `delivery_blob_invalid`、`delivery_blob_conflict`、
            `delivery_storage_unavailable`，条件见上；回读端口的错误原样传出。
    """
    _require_valid_blob(digest, body)
    target = blobs / digest
    if target.exists():
        if read_blob(digest) != body:
            raise KernelError("delivery_blob_conflict", "Workspace事务Blob发生冲突")
        return
    temporary = blobs / f".{digest}.{uuid4().hex}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    descriptor: int | None = None
    temporary_owned = False
    try:
        descriptor = os.open(temporary, flags, 0o600)
        temporary_owned = True
        _write_body(descriptor, body, checkpoint)
        os.close(descriptor)
        descriptor = None
        os.replace(temporary, target)
        _fsync_directory(blobs)
        if _controlled_io(lambda: read_blob(digest)) != body:
            raise OSError
    except UpstreamCheckpointError as error:
        raise error.error from None
    except OSError:
        raise KernelError("delivery_storage_unavailable", "Workspace事务Blob写入失败") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        # O_EXCL 成功才拥有清理权；创建失败时不能删除同名陌生文件。
        if temporary_owned:
            try:
                temporary.unlink()
            except OSError:
                pass


def _require_valid_blob(digest: str, body: bytes) -> None:
    """要求摘要格式合法、正文是不超过单文件上限的bytes，且正文的SHA-256等于摘要。

    Args:
        digest: 声称的摘要。
        body: 正文，必须恰好是`bytes`类型，不超过`MAX_TRANSACTION_FILE_BYTES`（8 MiB）。

    Raises:
        KernelError: `delivery_blob_invalid`，任一条件不成立。
    """
    if (
        not _valid_digest(digest)
        or type(body) is not bytes
        or len(body) > MAX_TRANSACTION_FILE_BYTES
        or hashlib.sha256(body).hexdigest() != digest
    ):
        raise KernelError("delivery_blob_invalid", "Workspace事务Blob与摘要不一致")


# 写入临时Blob时每次`os.write`最多写出的字节数（64 KiB）。
_WRITE_CHUNK_BYTES = 65_536


def _write_body(descriptor: int, body: bytes, checkpoint: Callable[[], None]) -> None:
    """分块写完正文并刷盘；每块之前与刷盘之前各调用一次检查点。

    Args:
        descriptor: 已打开的临时文件描述符（写模式）。
        body: 完整正文。
        checkpoint: 检查点。

    Raises:
        OSError: 写入返回0或负数字节，或写入、刷盘失败。
        UpstreamCheckpointError: 检查点抛出的异常（经`_controlled_io`包装）。
    """
    offset = 0
    while offset < len(body):
        _controlled_io(checkpoint)
        written = os.write(descriptor, body[offset : offset + _WRITE_CHUNK_BYTES])
        if written <= 0:
            raise OSError
        offset += written
    _controlled_io(checkpoint)
    os.fsync(descriptor)


def _valid_digest(value: str) -> bool:
    """判断是否是合法的Blob摘要：恰好64个小写十六进制字符的`str`。

    这一检查防止把`../`等路径片段当作摘要拼进CAS目录的文件名。

    Args:
        value: 待检查的值。

    Returns:
        合法时为`True`。
    """
    return (
        type(value) is str
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _fsync_directory(path: Path) -> None:
    """把目录项的变更刷到磁盘；只在POSIX上生效，其他平台不做任何事。

    Args:
        path: 目录路径。

    Raises:
        OSError: 打开或`fsync`目录失败。
    """
    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _prepare_directory(path: Path) -> None:
    """创建私有目录并核对：是真实目录而非符号链接；POSIX上属于当前用户且权限为0700。

    Windows上由`private_state_directory`创建并设置私有访问控制。账本保存完整用户代码，
    这一检查防止把它放进别的用户可读或被替换成符号链接的目录。

    Args:
        path: 要准备的目录（账本根或`blobs`子目录），不存在时连同父目录一起创建。

    Raises:
        KernelError: `delivery_store_invalid`，创建失败、不是真实目录、属主不是当前用户，
            或权限无法收为0700。
    """
    try:
        if os.name == "nt":
            from harnessix.workspace.windows_private_directory import private_state_directory

            private_state_directory(path, parents=True, exist_ok=True)
        else:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or path.is_symlink():
            raise OSError
        if os.name == "posix":
            path.chmod(0o700)
            info = path.stat(follow_symlinks=False)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise OSError
    except (OSError, KernelError):
        raise KernelError("delivery_store_invalid", "Workspace事务私有目录无效") from None
