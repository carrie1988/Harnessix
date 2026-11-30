"""Workspace事务的发布与核对：按计划逐个成员原子替换文件，中断后只凭观察判断进度。

发布规则：

- 只有批准指纹等于计划指纹、调用方持有该Workspace的有效租约时才写入。
- 成员按计划顺序逐个提交。写入前磁盘必须是该成员的前像；写入用同目录的临时文件加`rename`原子
  替换；写入后必须观察到后像，才把游标前移并记账。
- 对不上时不猜测：磁盘既非前像也非后像记为`diverged`，写完却观察不到后像记为`unknown`。

核对（`reconcile`）只读磁盘、不写文件：把每个成员归为前像或后像，据此把记录收敛为已发布、
在某个游标处中断，或`diverged`。

整笔事务不是文件系统级的原子操作：成员是逐个替换的，中途中断会留下“前几个已写”的中间状态，
由记录的游标如实反映。本模块不自动回滚；回滚是另一笔需要重新审批的事务。

POSIX的成员端口在本模块，Windows的在`windows_filesystem.py`。
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from harnessix.delivery.contracts import (
    TransactionState,
    WorkspaceFileVersion,
    WorkspaceMutation,
    WorkspaceTransactionRecord,
    transition_transaction_record,
)
from harnessix.delivery.file_modes import observed_permission_mode
from harnessix.delivery.preserved_mode_contracts import WorkspaceFileVersionV2
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore

if TYPE_CHECKING:
    from harnessix.delivery.planner import DesiredWorkspaceFile, PreparedWorkspaceTransaction
from harnessix.domain.errors import KernelError

# 事务只服务内置补丁与回滚：成员观察与发布都按写目标策略，密钥与证书文件可写（ADR 0172）。
from harnessix.tools.workspace import Workspace, identity, revision_state
from harnessix.workspace.contracts import WorkspaceLease, WorkspaceSnapshot
from harnessix.workspace.leases import WorkspaceLeaseStore
from harnessix.workspace.snapshot import capture_workspace_snapshot, verify_workspace_snapshot
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2
from harnessix.workspace.snapshot_v2 import verify_workspace_snapshot_v2

# 打开Workspace路径时允许的最大UTF-8字节数与最大路径段数。
_PATH_MAX_BYTES = 4096
_PATH_MAX_PARTS = 128
# 写入成员临时文件时每次`os.write`最多写出的字节数（64 KiB）。
_WRITE_CHUNK_BYTES = 65_536
# 已经结束、不再推进的事务状态；核对遇到这些状态时原样返回记录。
_SETTLED_STATES = frozenset({"published", "diverged", "unknown"})

# 打开父目录与成员文件用的标志；两者都不跟随符号链接。
_DIRECTORY_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NONBLOCK", 0)
)


def _checkpoint() -> None:
    """旧同步入口不新增整体期限；调用方可注入同一父操作检查。"""


def _fault(_: str) -> None:
    """只供崩溃边界测试替换；生产不注入行为。"""


class WorkspaceTransactionRuntime:
    """共享可恢复发布状态机；文件成员由POSIX或本地NTFS原生端口提交。

    自身没有状态：进度全部在Store的事务记录里，任何进程都可以凭事务ID接着发布或核对。
    并发由两层保证：Workspace租约让同一工作区同时只有一个写入者；Store的CAS让同一笔事务的记录
    不会被两个持有者各自推进。不拥有也不关闭传入的Store。
    """

    def __init__(
        self,
        store: SQLiteWorkspaceTransactionStore,
        leases: WorkspaceLeaseStore,
    ) -> None:
        self._store = store
        self._leases = leases

    def publish(
        self,
        transaction_id: UUID,
        root: str | Path,
        *,
        approval_fingerprint: str,
        lease: WorkspaceLease,
        checkpoint: Callable[[], None] | None = None,
    ) -> WorkspaceTransactionRecord:
        """在批准指纹和Workspace Lease仍匹配时发布事务；部分效果转入可恢复状态。

        反复调用`publish_next`直到全部成员发布。可以对中断过的事务再次调用：已写入的成员经观察
        确认后跳过；已发布的事务直接返回。

        Args:
            transaction_id: 事务ID。
            root: Workspace根目录。
            approval_fingerprint: 被批准的计划指纹，必须等于记录里计划的指纹。
            lease: 调用方持有的Workspace租约。
            checkpoint: 每个成员之前调用的取消与期限检查。

        Returns:
            状态为`published`的记录。

        Raises:
            KernelError: 见`publish_next`。
        """
        control = checkpoint or _checkpoint
        while True:
            record = self.publish_next(
                transaction_id,
                root,
                approval_fingerprint=approval_fingerprint,
                lease=lease,
                checkpoint=control,
            )
            if record.state == "published":
                return record

    def publish_next(
        self,
        transaction_id: UUID,
        root: str | Path,
        *,
        approval_fingerprint: str,
        lease: WorkspaceLease,
        checkpoint: Callable[[], None] | None = None,
    ) -> WorkspaceTransactionRecord:
        """最多提交一个有界成员，供异步Owner在成员之间建立取消检查点。

        首次调用时核对来源快照仍与规划时相同，并进入`publishing`；对中断过的事务先核对磁盘再续发。
        返回的记录不是`published`时，调用方应继续调用。

        Raises:
            KernelError: `delivery_approval_mismatch`批准指纹不是该计划的；
                `delivery_platform_unsupported`计划的平台与本机不同；
                `delivery_not_executable`事务已是`diverged`或`unknown`，或核对后不能安全续发；
                `workspace_lease_lost`租约不属于该Workspace，或已失效；
                `execution_plan_stale`来源快照已变化；
                `delivery_source_changed`当前成员既不是前像也不是后像，记录转为`diverged`；
                `delivery_effect_unknown`写入后观察不到后像，记录转为`unknown`；
                `delivery_storage_unavailable`成员写入失败。
        """

        return _publish_next(
            self,
            transaction_id,
            root,
            approval_fingerprint=approval_fingerprint,
            lease=lease,
            checkpoint=checkpoint or _checkpoint,
        )

    def reconcile(self, transaction_id: UUID, root: str | Path) -> WorkspaceTransactionRecord:
        """只凭磁盘观察核对一笔未完成事务的进度并更新记录；不写任何Workspace文件。

        逐个成员观察磁盘，归为“等于前像”或“等于后像”：

        - 全部是后像：记为`published`。但记录仍是`prepared`（本事务从未开始写）时记为`diverged`
          （`delivery_unowned_effect`）：这些效果不是本事务造成的。
        - 后像恰好是计划顺序的前若干个、其余是前像：记为在该处`interrupted`；`prepared`的记录
          保持不变。
        - 有成员两者都不是，或已写的成员不是顺序前缀：记为`diverged`。

        已是`published`、`diverged`或`unknown`的记录原样返回。

        Raises:
            KernelError: `delivery_transaction_not_found`；`delivery_platform_unsupported`计划的
                平台与本机不同；`delivery_observation_failed`成员无法观察；
                `delivery_transaction_stale`记录已被别的持有者推进。
        """
        record = self._store.load(transaction_id)
        if record.state in _SETTLED_STATES:
            return record
        facts = _observe_members(record, Path(root))
        mutations = record.plan.mutations
        published = _matching_members(facts, [item.after for item in mutations])
        unpublished = _matching_members(facts, [item.before for item in mutations])
        progress = _reconciled_progress(record, published, unpublished, member_count=len(facts))
        if progress is None:
            return record
        state, cursor, error_code = progress
        return self._advance(record, state, cursor, error_code=error_code)

    def build_rollback(
        self,
        transaction_id: UUID,
        root: str | Path,
        *,
        request_id: str,
        rollback_id: UUID | None = None,
        now: datetime | None = None,
        checkpoint: Callable[[], None] | None = None,
    ) -> WorkspaceTransactionRecord:
        """在原Workspace中规划独立回滚；拒绝根重定位或规划期间的目录置换。

        回滚是一笔新事务：以原事务每个成员的后像为前置条件、前像为目标，保存为`prepared`记录后
        返回。它需要自己的批准与发布；本方法不写Workspace文件。

        Args:
            transaction_id: 要回滚的事务，必须已是`published`。
            root: Workspace根目录，必须仍是原事务的那个Workspace。
            request_id: 回滚事务的幂等键。
            rollback_id: 回滚事务的ID，缺省随机生成。
            now: 回滚计划的创建时间。
            checkpoint: 规划期间调用的取消与期限检查。

        Raises:
            KernelError: `delivery_rollback_invalid`原事务不是`published`；
                `delivery_source_changed`根已不是原Workspace；
                `delivery_record_invalid`原事务的前像不完整；
                其余见`prepare_workspace_transaction`与`SQLiteWorkspaceTransactionStore.save`。
        """

        return _build_rollback(
            self,
            transaction_id,
            root,
            request_id=request_id,
            rollback_id=rollback_id,
            now=now,
            checkpoint=checkpoint or _checkpoint,
        )

    def _advance(
        self,
        record: WorkspaceTransactionRecord,
        state: TransactionState,
        cursor: int,
        *,
        error_code: str | None = None,
    ) -> WorkspaceTransactionRecord:
        """构造下一条记录并经Store以CAS保存；别的持有者已推进时由Store拒绝。"""
        updated = transition_transaction_record(
            record,
            state=state,
            cursor=cursor,
            now=datetime.now(UTC),
            error_code=error_code,
        )
        self._store.transition(record, updated)
        return updated

    def _assert_lease(self, record: WorkspaceTransactionRecord, lease: WorkspaceLease) -> None:
        """要求租约属于该事务的Workspace，且在租约Store里仍然有效。"""
        if lease.workspace_id != record.plan.source.workspace_id:
            raise KernelError("workspace_lease_lost", "Workspace事务租约不属于当前来源")
        self._leases.assert_current(lease)


def _matching_members(
    facts: tuple[WorkspaceFileVersion, ...], versions: list[WorkspaceFileVersion]
) -> tuple[int, ...]:
    """返回观察结果与给定版本相同的成员下标，按计划顺序排列。"""
    return tuple(
        index
        for index, (fact, version) in enumerate(zip(facts, versions, strict=True))
        if same_file_version(fact, version)
    )


# 核对得出的新进度：(新状态, 新游标, 原因码)。
type _ReconciledProgress = tuple[TransactionState, int, str | None]


def _reconciled_progress(
    record: WorkspaceTransactionRecord,
    published: tuple[int, ...],
    unpublished: tuple[int, ...],
    *,
    member_count: int,
) -> _ReconciledProgress | None:
    """由成员的观察分类算出记录应推进到的进度；记录不需要改变时返回None。

    `published`是观察到后像的成员下标，`unpublished`是观察到前像的成员下标。判定顺序：
    1. 全部是后像：记录是`prepared`（本事务从未开始写）时为`diverged`
       （`delivery_unowned_effect`），否则为`published`，游标等于成员数。
    2. 有成员既不是前像也不是后像：`diverged`（`delivery_source_changed`），游标不变。
    3. 观察到后像的成员不是计划顺序的前若干个，或其余成员不全是前像：`diverged`
       （`delivery_order_diverged`），游标不变。
    4. 记录是`prepared`，或记录已是`interrupted`且游标就在后像数处：不需要改变。
    5. 其余：`interrupted`，游标等于后像的个数。
    """
    if len(published) == member_count:
        if record.state == "prepared":
            return "diverged", 0, "delivery_unowned_effect"
        return "published", member_count, None
    if len(unpublished) + len(published) != member_count:
        return "diverged", record.cursor, "delivery_source_changed"
    is_published_prefix = published == tuple(range(len(published)))
    is_rest_unpublished = unpublished == tuple(range(len(published), member_count))
    if not is_published_prefix or not is_rest_unpublished:
        return "diverged", record.cursor, "delivery_order_diverged"
    if record.state == "prepared":
        return None
    if record.state == "interrupted" and record.cursor == len(published):
        return None
    return "interrupted", len(published), None


def _build_rollback(
    runtime: WorkspaceTransactionRuntime,
    transaction_id: UUID,
    root: str | Path,
    *,
    request_id: str,
    rollback_id: UUID | None,
    now: datetime | None,
    checkpoint: Callable[[], None],
) -> WorkspaceTransactionRecord:
    """绑定原根后构造逆向目标，并在独立Planner捕获之后才保存新事务。

    步骤：
    1. 原事务必须已是`published`，否则抛出`delivery_rollback_invalid`。
    2. 捕获根身份，必须仍是原事务的Workspace，否则抛出`delivery_source_changed`。
    3. 由原事务每个成员的前像构造回滚目标（`_rollback_targets`）。
    4. 按原快照代际选用规划器，规划回滚事务（`_plan_rollback`）。
    5. 规划捕获的根身份必须仍与第2步相同，否则抛出`delivery_source_changed`，不保存；
       相同时保存为`prepared`记录并返回。
    """

    checkpoint()
    original = runtime._store.load(transaction_id)
    if original.state != "published":
        raise KernelError("delivery_rollback_invalid", "只有已发布事务可以创建Rollback")
    # 只比较根身份，不拿发布前的资源Revision校验发布后的合法文件内容。
    current_root = capture_workspace_snapshot(root, platform=original.plan.source.platform)
    if current_root.workspace_id != original.plan.source.workspace_id:
        raise KernelError("delivery_source_changed", "Rollback来源Workspace身份已变化")
    desired = _rollback_targets(runtime, original, checkpoint)
    checkpoint()
    prepared = _plan_rollback(
        runtime,
        original,
        root,
        desired,
        request_id=request_id,
        transaction_id=rollback_id or uuid4(),
        now=now or datetime.now(UTC),
        checkpoint=checkpoint,
    )
    # Planner独立捕获完整来源；根在两次捕获之间被替换时不能保存新批准计划。
    if prepared.plan.source.workspace_id != current_root.workspace_id:
        raise KernelError("delivery_source_changed", "Rollback来源Workspace身份已变化")
    return runtime._store.save(prepared)


def _rollback_targets(
    runtime: WorkspaceTransactionRuntime,
    original: WorkspaceTransactionRecord,
    checkpoint: Callable[[], None],
) -> dict[str, DesiredWorkspaceFile]:
    """由原事务每个成员的前像构造回滚的目标状态：原先不存在的文件删除，其余恢复原正文与权限。

    原正文从Store的Blob读出；每处理一个成员前调用一次`checkpoint`。

    Raises:
        KernelError: `delivery_record_invalid`，某个现有文件的前像缺少摘要或权限；
            读取Blob的错误见`SQLiteWorkspaceTransactionStore.blob`。
    """
    from harnessix.delivery.planner import DesiredWorkspaceFile

    desired: dict[str, DesiredWorkspaceFile] = {}
    for mutation in original.plan.mutations:
        checkpoint()
        if mutation.before.presence == "absent":
            desired[mutation.path] = DesiredWorkspaceFile(None)
            continue
        if mutation.before.sha256 is None or mutation.before.mode is None:
            raise KernelError("delivery_record_invalid", "Rollback来源版本不完整")
        desired[mutation.path] = DesiredWorkspaceFile(
            runtime._store.blob(mutation.before.sha256), mutation.before.mode
        )
    return desired


def _plan_rollback(
    runtime: WorkspaceTransactionRuntime,
    original: WorkspaceTransactionRecord,
    root: str | Path,
    desired: dict[str, DesiredWorkspaceFile],
    *,
    request_id: str,
    transaction_id: UUID,
    now: datetime,
    checkpoint: Callable[[], None],
) -> PreparedWorkspaceTransaction:
    """规划回滚事务，规划器与原事务的快照代际一致。

    原快照带完整父目录历史（`WorkspaceSnapshotV2`）时用`prepare_workspace_transaction_v2`，
    新Blob直接写进Store；否则用`prepare_workspace_transaction`。平台沿用原快照的平台。
    """
    from harnessix.delivery.planner import prepare_workspace_transaction

    if isinstance(original.plan.source, WorkspaceSnapshotV2):
        from harnessix.delivery.planner_v2 import prepare_workspace_transaction_v2

        return prepare_workspace_transaction_v2(
            root,
            desired,
            request_id=request_id,
            transaction_id=transaction_id,
            now=now,
            platform=original.plan.source.platform,
            checkpoint=checkpoint,
            write_blob=runtime._store.put_blob,
            read_blob=runtime._store.blob,
        )
    return prepare_workspace_transaction(
        root,
        desired,
        request_id=request_id,
        transaction_id=transaction_id,
        now=now,
        platform=original.plan.source.platform,
    )


class _MissingParent(FileNotFoundError):
    """成员的父目录链上有缺失段；只在本模块内表示“该成员文件必然不存在”。"""


@contextmanager
def _parent(
    workspace: Workspace, path: str, *, create_missing: bool = False
) -> Iterator[tuple[int, str]]:
    """逐段no-follow固定成员的父目录链。

    create_missing只用于新建文件成员（ADR 0137）：缺失段用mkdir补建，mkdir不跟随符号链接，
    补建后的段仍经同一类型与身份检查。块内失败时只删除本次补建且仍为空的目录，不触碰原有目录。
    """
    parts = workspace.parts(path)
    if not parts:
        raise KernelError("delivery_path_denied", "Workspace事务不能写根目录")
    with ExitStack() as stack:
        descriptor = workspace._current_root()
        stack.callback(os.close, descriptor)
        root_device = os.fstat(descriptor).st_dev
        links: list[tuple[int, str, int]] = []
        created: list[tuple[int, str]] = []
        try:
            for component in parts[:-1]:
                parent = descriptor
                try:
                    before = os.stat(component, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    if not create_missing:
                        raise _MissingParent from None
                    _make_directory(parent, component, created)
                    before = os.stat(component, dir_fd=parent, follow_symlinks=False)
                Workspace._check_type(before, directory=True)
                descriptor = os.open(component, _DIRECTORY_FLAGS, dir_fd=parent)
                stack.callback(os.close, descriptor)
                after = os.fstat(descriptor)
                Workspace._check_type(after, directory=True)
                if after.st_dev != root_device or identity(before) != identity(after):
                    raise KernelError("delivery_source_changed", "Workspace事务父目录已经变化")
                links.append((parent, component, descriptor))
            yield descriptor, parts[-1]
            os.close(workspace._current_root())
            for parent, component, child in links:
                current = os.stat(component, dir_fd=parent, follow_symlinks=False)
                if identity(current) != identity(os.fstat(child)):
                    raise KernelError("delivery_source_changed", "Workspace事务父目录已经变化")
        except BaseException:
            _remove_empty_directories(created)
            raise


def _make_directory(parent: int, name: str, created: list[tuple[int, str]]) -> None:
    """补建一个父目录并落盘目录项；权限不超过0755，仍受进程umask收窄。

    mkdir一成功就登记，落盘失败时调用方的清理也能删除这个目录。
    """
    try:
        os.mkdir(name, 0o755, dir_fd=parent)
        created.append((parent, name))
        os.fsync(parent)
    except OSError:
        raise KernelError("delivery_storage_unavailable", "Workspace事务父目录创建失败") from None


def _remove_empty_directories(directories: list[tuple[int, str]]) -> None:
    """由深到浅删除仍为空的目录；rmdir对非空目录和符号链接都会失败，失败即保留。"""
    for parent, name in reversed(directories):
        try:
            os.rmdir(name, dir_fd=parent)
            os.fsync(parent)
        except OSError:
            return


def _observe(
    root: Path, path: str, *, source: WorkspaceSnapshot | WorkspaceSnapshotV2 | None = None
) -> WorkspaceFileVersion:
    """观察一个成员在磁盘上的当前版本；父目录链上有缺失段时视为文件不存在。"""
    if os.name == "nt":
        from harnessix.delivery.windows_filesystem import observe_windows_file

        return observe_windows_file(root, path, source=source)
    try:
        with Workspace(
            root, path_max_bytes=_PATH_MAX_BYTES, path_max_parts=_PATH_MAX_PARTS, patch_targets=True
        ) as workspace:
            with _parent(workspace, path) as (parent, name):
                return _observe_at(parent, name)
    except KernelError:
        raise
    except _MissingParent:
        return WorkspaceFileVersionV2(presence="absent", size=0)
    except (OSError, ValueError):
        raise KernelError("delivery_observation_failed", "Workspace事务文件观察失败") from None


def _observe_members(
    record: WorkspaceTransactionRecord, root: Path
) -> tuple[WorkspaceFileVersion, ...]:
    """只观察原平台的全部成员；Windows逐成员绑定原Root，不执行恢复写入。"""

    _assert_platform(record.plan.source)
    return tuple(
        _observe(root, item.path, source=record.plan.source) for item in record.plan.mutations
    )


def same_file_version(observed: WorkspaceFileVersion, recorded: WorkspaceFileVersion) -> bool:
    """按字段比较观察结果与记录：观察总是给出真实权限，记录可能属于任一代际。"""
    return (observed.presence, observed.sha256, observed.size, observed.mode) == (
        recorded.presence,
        recorded.sha256,
        recorded.size,
        recorded.mode,
    )


def _observe_at(parent: int, name: str) -> WorkspaceFileVersion:
    """观察磁盘上的真实状态（含0644/0755以外的普通权限）；特殊位文件拒绝。"""
    try:
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return WorkspaceFileVersionV2(presence="absent", size=0)
    Workspace._check_type(before, directory=False)
    descriptor = os.open(name, _FILE_FLAGS, dir_fd=parent)
    try:
        opened = os.fstat(descriptor)
        if identity(before) != identity(opened):
            raise KernelError("delivery_source_changed", "Workspace事务文件对象已经变化")
        body = bytearray()
        while len(body) <= 8 * 1024 * 1024:
            chunk = os.read(descriptor, min(65_536, 8 * 1024 * 1024 + 1 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
        if len(body) > 8 * 1024 * 1024:
            raise KernelError("delivery_plan_limit", "Workspace事务文件超过上限")
        after = os.fstat(descriptor)
        if revision_state(opened) != revision_state(after) or len(body) != after.st_size:
            raise KernelError("delivery_source_changed", "Workspace事务文件读取期间变化")
        return WorkspaceFileVersionV2(
            presence="file",
            sha256=hashlib.sha256(body).hexdigest(),
            size=len(body),
            mode=observed_permission_mode(after.st_mode),
        )
    finally:
        os.close(descriptor)


def _apply(
    store: SQLiteWorkspaceTransactionStore,
    root: Path,
    transaction_id: UUID,
    index: int,
    mutation: WorkspaceMutation,
) -> None:
    """把一个成员从前像改成后像；只写文件，不记账。

    POSIX上：固定父目录链后再观察一次，必须仍是前像。删除直接`unlink`；写入则在同一目录建临时
    文件，写入、设权限、刷盘，再确认一次前像未变后用`rename`原子替换，最后刷目录项。
    调用方在返回后重新观察磁盘，确认后像才前移游标。
    """
    if os.name == "nt":
        from harnessix.delivery.windows_filesystem import apply_windows_mutation

        apply_windows_mutation(
            store,
            root,
            transaction_id,
            index,
            mutation,
            source=store.load(transaction_id).plan.source,
            checkpoint=_fault,
        )
        return
    with Workspace(
        root, path_max_bytes=_PATH_MAX_BYTES, path_max_parts=_PATH_MAX_PARTS, patch_targets=True
    ) as workspace:
        # 只有新建文件的成员补建父目录；修改与删除的目标必然已有父目录。
        creates_file = mutation.before.presence == "absent"
        with _parent(workspace, mutation.path, create_missing=creates_file) as (parent, name):
            if not same_file_version(_observe_at(parent, name), mutation.before):
                raise KernelError("delivery_source_changed", "Workspace事务成员提交前已经漂移")
            if mutation.after.presence == "absent":
                os.unlink(name, dir_fd=parent)
                os.fsync(parent)
                return
            if mutation.after.sha256 is None or mutation.after.mode is None:
                raise KernelError("delivery_record_invalid", "Workspace事务目标版本不完整")
            body = store.blob(mutation.after.sha256)
            temporary = f".harnessix-{transaction_id.hex}-{index}-{uuid4().hex}.tmp"
            _replace_member_file(
                parent,
                name,
                temporary,
                body,
                mode=mutation.after.mode,
                expected_before=mutation.before,
            )


def _replace_member_file(
    parent: int,
    name: str,
    temporary: str,
    body: bytes,
    *,
    mode: int,
    expected_before: WorkspaceFileVersion,
) -> None:
    """在父目录`parent`里先写临时文件，再用`rename`原子替换成员文件`name`。

    步骤：以`O_EXCL`、不跟随符号链接、权限0600新建临时文件；分块写完正文；把权限设为`mode`；
    刷盘；再观察一次成员文件，必须仍等于`expected_before`；`os.replace`原子替换；刷父目录项。无论成功与否，
    最后都关闭描述符并尝试删除临时文件（替换成功后临时文件名已不存在，删除失败被忽略）。

    Raises:
        KernelError: `delivery_source_changed`，替换前成员文件已不是前像；
            `delivery_storage_unavailable`，创建、写入、刷盘或替换时出现`OSError`。
    """
    descriptor: int | None = None
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=parent,
        )
        offset = 0
        while offset < len(body):
            written = os.write(descriptor, body[offset : offset + _WRITE_CHUNK_BYTES])
            if written <= 0:
                raise OSError
            offset += written
        os.fchmod(descriptor, mode)
        os.fsync(descriptor)
        if not same_file_version(_observe_at(parent, name), expected_before):
            raise KernelError("delivery_source_changed", "Workspace事务成员替换前已经漂移")
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    except KernelError:
        raise
    except OSError:
        raise KernelError("delivery_storage_unavailable", "Workspace事务成员写入失败") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        try:
            os.unlink(temporary, dir_fd=parent)
        except OSError:
            pass


def _publish_next(
    runtime: WorkspaceTransactionRuntime,
    transaction_id: UUID,
    root: str | Path,
    *,
    approval_fingerprint: str,
    lease: WorkspaceLease,
    checkpoint: Callable[[], None],
) -> WorkspaceTransactionRecord:
    """复核执行资格并最多提交一个Workspace事务成员。"""

    record = _prepare_publication(
        runtime,
        transaction_id,
        root,
        approval_fingerprint=approval_fingerprint,
        lease=lease,
        checkpoint=checkpoint,
    )
    if record.state == "published":
        return record
    index = record.cursor
    mutation = record.plan.mutations[index]
    runtime._assert_lease(record, lease)
    current = _observe(Path(root), mutation.path, source=record.plan.source)
    if same_file_version(current, mutation.after):
        record = runtime._advance(record, "publishing", index + 1)
    elif not same_file_version(current, mutation.before):
        diverged = runtime._advance(record, "diverged", index, error_code="delivery_source_changed")
        raise KernelError(
            "delivery_source_changed",
            f"Workspace事务路径已经漂移：{mutation.path}；状态={diverged.state}",
        )
    else:
        try:
            _apply(runtime._store, Path(root), transaction_id, index, mutation)
            _fault(f"effect_applied:{index}")
        except KernelError:
            reconciled = runtime.reconcile(transaction_id, root)
            if reconciled.state == "published":
                return reconciled
            raise
        observed = _observe(Path(root), mutation.path, source=record.plan.source)
        if not same_file_version(observed, mutation.after):
            unknown = runtime._advance(
                record, "unknown", index, error_code="delivery_effect_unknown"
            )
            raise KernelError(
                "delivery_effect_unknown",
                f"Workspace事务效果无法证明：{mutation.path}；状态={unknown.state}",
            )
        record = runtime._advance(record, "publishing", index + 1)
        _fault(f"member_recorded:{index}")
    if record.cursor == len(record.plan.mutations):
        return runtime._advance(record, "published", record.cursor)
    return record


def _prepare_publication(
    runtime: WorkspaceTransactionRuntime,
    transaction_id: UUID,
    root: str | Path,
    *,
    approval_fingerprint: str,
    lease: WorkspaceLease,
    checkpoint: Callable[[], None],
) -> WorkspaceTransactionRecord:
    """复核批准、平台、租约和可恢复状态，但不提交文件成员。"""

    checkpoint()
    record = runtime._store.load(transaction_id)
    checkpoint()
    if approval_fingerprint != record.plan.fingerprint:
        raise KernelError("delivery_approval_mismatch", "Workspace事务批准指纹不匹配")
    _assert_platform(record.plan.source)
    if record.state == "published":
        return record
    if record.state in {"diverged", "unknown"}:
        raise KernelError("delivery_not_executable", "Workspace事务已处于不可执行终态")
    runtime._assert_lease(record, lease)
    if record.state == "prepared":
        if isinstance(record.plan.source, WorkspaceSnapshotV2):
            verify_workspace_snapshot_v2(
                record.plan.source,
                root,
                checkpoint=checkpoint,
                read_blob=runtime._store.blob,
                patch_targets=True,
            )
        else:
            verify_workspace_snapshot(record.plan.source, root, patch_targets=True)
        record = runtime._advance(record, "publishing", 0)
    else:
        record = runtime.reconcile(transaction_id, root)
        if record.state == "published":
            return record
        if record.state != "interrupted":
            raise KernelError("delivery_not_executable", "Workspace事务不能安全恢复")
        record = runtime._advance(record, "publishing", record.cursor)
    if record.cursor == len(record.plan.mutations):
        return runtime._advance(record, "published", record.cursor)
    return record


def _assert_platform(source: WorkspaceSnapshot | WorkspaceSnapshotV2) -> None:
    """跨宿主历史不能落入另一平台的观察/执行端口，也不能据此追认效果。"""

    native_platform = "windows" if os.name == "nt" else "posix"
    if os.name not in {"posix", "nt"} or source.platform != native_platform:
        raise KernelError(
            "delivery_platform_unsupported", "Workspace事务来源平台与本机安全写端口不一致"
        )
