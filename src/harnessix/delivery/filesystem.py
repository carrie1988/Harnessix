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

# 打开Workspace路径时允许的最大UTF-8字节数；与`planner._PATH_MAX_BYTES`和快照捕获
# （`workspace/snapshot.py`）的取值相同，保证能规划的路径在发布与核对时也能打开。
_PATH_MAX_BYTES = 4096
# 打开Workspace路径时允许的最大路径段数；与`planner._PATH_MAX_PARTS`和快照捕获的取值相同。
_PATH_MAX_PARTS = 128
# 写入成员临时文件时每次`os.write`最多写出的字节数（64 KiB）。
_WRITE_CHUNK_BYTES = 65_536
# 已经结束、不再推进的事务状态；核对遇到这些状态时原样返回记录。
_SETTLED_STATES = frozenset({"published", "diverged", "unknown"})

# 打开父目录用的标志：只读、必须是目录（`O_DIRECTORY`）、末段是符号链接时打开失败
# （`O_NOFOLLOW`）、子进程不继承（`O_CLOEXEC`）。平台没有某个标志时按0处理。
_DIRECTORY_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
# 打开成员文件读取正文用的标志：只读、不跟随符号链接、子进程不继承；`O_NONBLOCK`使
# 打开FIFO等特殊文件时不会阻塞（类型检查在打开前已拒绝它们，这里防的是检查后被替换的窗口）。
_FILE_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NONBLOCK", 0)
)


def _checkpoint() -> None:
    """调用方没有传入`checkpoint`时使用的空检查：不检查取消，也不施加整体期限。

    同步入口（`publish`、`publish_next`、`build_rollback`）的`checkpoint`参数缺省时用它；
    需要取消与期限的调用方（如`WorkspaceTransactionActionExecutor`）传入自己的检查函数。
    """


def _fault(_: str) -> None:
    """故障注入点：生产实现什么也不做，崩溃边界测试用`monkeypatch`替换它模拟在该点进程退出。

    `_publish_next`在成员文件写完后调用`_fault("effect_applied:<下标>")`，在游标记账后调用
    `_fault("member_recorded:<下标>")`；Windows端口把它作为`checkpoint`传给`apply_windows_mutation`。

    Args:
        _: 故障点名字，形如`effect_applied:0`；生产实现忽略。
    """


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
        """保存事务Store与租约Store的引用；不打开文件、不读写数据库。

        Args:
            store: 事务记录与内容Blob所在的Store；发布、核对和回滚规划都经它读写记录，
                调用方负责它的打开与关闭。
            leases: Workspace租约Store；每个成员写入前经它确认调用方的租约仍然有效。
        """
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
            transaction_id: 要发布的事务ID，必须已由`SQLiteWorkspaceTransactionStore.save`保存。
            root: Workspace根目录的绝对路径，必须是计划来源快照所在的那个目录。
            approval_fingerprint: 被批准的计划指纹，必须等于记录里计划的指纹。
            lease: 调用方持有的Workspace租约，必须属于计划来源的Workspace且仍然有效。
            checkpoint: 每次加载记录、每个成员之前调用的取消与期限检查；它抛出的异常原样向上传出，
                此时已提交的成员保留，记录停在当时的游标处。`None`表示不检查（见`_checkpoint`）。

        Returns:
            状态为`published`的记录。

        Raises:
            KernelError: 见`publish_next`；任何一次`publish_next`抛错都结束循环，
                已提交的成员不撤销。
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
        返回的记录不是`published`时，调用方应继续调用。步骤与每一步的失败去向见`_publish_next`。

        Args:
            transaction_id: 要发布的事务ID，必须已由Store保存。
            root: Workspace根目录的绝对路径，必须是计划来源快照所在的那个目录。
            approval_fingerprint: 被批准的计划指纹，必须等于记录里计划的指纹。
            lease: 调用方持有的Workspace租约，必须属于计划来源的Workspace且仍然有效。
            checkpoint: 加载记录前后与快照复核期间调用的取消与期限检查；它抛出的异常原样向上传出，
                不提交本次成员。`None`表示不检查。

        Returns:
            推进后的记录：状态为`publishing`且游标前移了一个成员，或全部成员完成后的`published`
            记录（事务原本已是`published`时原样返回）。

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

        已是`published`、`diverged`或`unknown`的记录原样返回。判定细则见`_reconciled_progress`。

        Args:
            transaction_id: 要核对的事务ID。
            root: Workspace根目录的绝对路径，必须是计划来源快照所在的那个目录。

        Returns:
            核对后的记录：需要改变时是经Store以CAS保存的新记录，不需要改变时是原记录。

        Raises:
            KernelError: `delivery_transaction_not_found`；`delivery_platform_unsupported`计划的
                平台与本机不同；`delivery_observation_failed`成员无法观察；
                `delivery_source_changed`成员文件或父目录在观察期间被替换；
                `delivery_plan_limit`成员文件超过 8 MiB；
                `delivery_transaction_stale`记录已被别的持有者推进。观察失败时记录不变。
            ReadToolError: POSIX上成员路径被读取策略拒绝、父目录段是符号链接或不是目录、根目录
                已被替换时，由`tools.workspace.Workspace`抛出并原样传出（不转换为`KernelError`）。
        """
        record = self._store.load(transaction_id)
        if record.state in _SETTLED_STATES:
            return record
        # 1. 观察全部成员；任一成员观察失败即抛错，记录不变。
        facts = _observe_members(record, Path(root))
        mutations = record.plan.mutations
        # 2. 分别找出观察结果等于后像（已发布）与等于前像（未发布）的成员下标。
        published = _matching_members(facts, [item.after for item in mutations])
        unpublished = _matching_members(facts, [item.before for item in mutations])
        # 3. 由分类算出新进度；不需要改变时原样返回，否则以CAS写入新记录。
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
            root: Workspace根目录，必须仍是原事务的那个Workspace（按快照的`workspace_id`判断，
                目录内容变化不影响这一判断）。
            request_id: 回滚事务的幂等键（1～128个字符），Store以它识别重复请求。
            rollback_id: 回滚事务的ID；`None`时随机生成（`uuid4`）。
            now: 回滚计划的创建时间，必须带时区；`None`时取当前UTC时间。
            checkpoint: 规划期间调用的取消与期限检查；它抛出的异常原样向上传出，此时不保存新事务。
                `None`表示不检查。

        Returns:
            新保存的回滚事务记录，状态为`prepared`、游标为0；原事务记录不变。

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
        """构造下一条记录并经Store以CAS保存；别的持有者已推进时由Store拒绝。

        新记录的序号比`record`大一，时间戳取当前UTC时间；合法性（状态迁移、游标不回退）由
        `transition_transaction_record`与`SQLiteWorkspaceTransactionStore.transition`检查。

        Args:
            record: 调用方刚加载或刚保存的当前记录，作为CAS的旧值。
            state: 目标状态，必须是`record.state`允许迁入的状态。
            cursor: 新游标，即已确认到达后像的成员个数；不得小于`record.cursor`。
            error_code: 进入`diverged`或`unknown`时记录的原因码；其他迁移传`None`。

        Returns:
            已保存的新记录。

        Raises:
            KernelError: `delivery_transition_invalid`迁移不合法；`delivery_transaction_stale`
                库里的记录已被别的持有者推进；其余见`SQLiteWorkspaceTransactionStore.transition`。
                保存失败时库里的记录保持`record`。
        """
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
        """要求租约属于该事务的Workspace，且在租约Store里仍然有效。

        这一检查防止两个写入者同时发布同一Workspace：租约被别人接管或过期后，旧持有者不能再写下一个成员。

        Args:
            record: 当前事务记录；用它的来源快照的`workspace_id`比对租约。
            lease: 调用方持有的租约。

        Raises:
            KernelError: `workspace_lease_lost`，租约的`workspace_id`不是计划来源的Workspace；
                租约已失效或被接管时由`WorkspaceLeaseStore.assert_current`抛出的错误原样传出。
        """
        if lease.workspace_id != record.plan.source.workspace_id:
            raise KernelError("workspace_lease_lost", "Workspace事务租约不属于当前来源")
        self._leases.assert_current(lease)


def _matching_members(
    facts: tuple[WorkspaceFileVersion, ...], versions: list[WorkspaceFileVersion]
) -> tuple[int, ...]:
    """返回观察结果与给定版本相同的成员下标，按计划顺序排列。

    Args:
        facts: 每个成员在磁盘上的观察结果，按计划顺序排列。
        versions: 与`facts`逐一对应的比较对象（全部成员的前像或全部成员的后像）；
            长度必须与`facts`相同，否则`zip(strict=True)`抛出`ValueError`。

    Returns:
        观察结果与对应版本相同（见`same_file_version`）的成员下标，升序；没有时为空元组。
    """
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

    一个成员的前像与后像不会相同（`WorkspaceMutation`拒绝`before == after`），所以同一下标
    不会同时出现在两个元组里。

    Args:
        record: 当前事务记录，状态不是`published`、`diverged`或`unknown`。
        published: 观察到后像的成员下标，升序。
        unpublished: 观察到前像的成员下标，升序。
        member_count: 计划的成员总数。

    Returns:
        `(新状态, 新游标, 原因码)`；原因码只在`diverged`时非`None`。记录不需要改变时返回`None`。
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

    第2步在读取原Blob之前完成，所以别的目录、被移走后重建的原路径都拿不到原事务的正文。
    第2步与第5步两次比较之间不是原子的；第5步之后的外部变更由新事务发布前的快照复核、
    逐成员前像核对与租约承担。任一步失败都不写Workspace文件，也不保存新事务。

    Args:
        runtime: 提供Store的运行时。
        transaction_id: 要回滚的原事务ID。
        root: Workspace根目录。
        request_id: 回滚事务的幂等键。
        rollback_id: 回滚事务的ID；`None`时随机生成。
        now: 回滚计划的创建时间；`None`时取当前UTC时间。
        checkpoint: 取消与期限检查，在加载原记录前、规划前以及逐成员处理时调用。

    Returns:
        新保存的`prepared`回滚事务记录。

    Raises:
        KernelError: 见`WorkspaceTransactionRuntime.build_rollback`。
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

    Args:
        runtime: 提供Store的运行时，原正文从它的Blob读取。
        original: 已发布的原事务记录。
        checkpoint: 每个成员之前调用的取消与期限检查；它抛出的异常原样传出。

    Returns:
        以成员路径为键的回滚目标：原先不存在的成员为删除（`DesiredWorkspaceFile(None)`），
        其余为原前像的完整正文与权限。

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

    Args:
        runtime: 提供Store的运行时；第2代规划器经它的`put_blob`与`blob`写入和读取Blob。
        original: 已发布的原事务记录，决定规划器代际与平台。
        root: Workspace根目录。
        desired: 回滚目标，见`_rollback_targets`。
        request_id: 回滚事务的幂等键。
        transaction_id: 回滚事务的ID。
        now: 回滚计划的创建时间，带时区。
        checkpoint: 取消与期限检查；只有第2代规划器使用，第1代规划器不接受这个参数。

    Returns:
        规划好的回滚事务（尚未保存为记录）。第1代的Blob在返回值里，第2代的Blob已写入Store。

    Raises:
        KernelError: 见`prepare_workspace_transaction`与`prepare_workspace_transaction_v2`。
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
    """成员的父目录链上有缺失段；只在本模块内表示“该成员文件必然不存在”。

    由`_parent`在`create_missing=False`且某一段不存在时抛出，`_observe`捕获后返回`absent`。
    """


@contextmanager
def _parent(
    workspace: Workspace, path: str, *, create_missing: bool = False
) -> Iterator[tuple[int, str]]:
    """逐段no-follow固定成员的父目录链。

    create_missing只用于新建文件成员（ADR 0137）：缺失段用mkdir补建，mkdir不跟随符号链接，
    补建后的段仍经同一类型与身份检查。块内失败时只删除本次补建且仍为空的目录，不触碰原有目录。

    流程：
    1. 按Workspace策略校验路径并拆成路径段；根目录本身不能作为成员。
    2. 从重新打开并核对过身份的根目录描述符出发，逐段`lstat`（不跟随链接）、检查是目录，
       再以`O_NOFOLLOW`打开并`fstat`：打开前后身份`(st_dev, st_ino)`必须相同、设备号必须等于根的
       设备号。身份不同说明检查与打开之间该段被替换；设备号不同说明该段是另一文件系统的挂载点。
    3. 把末级父目录描述符与文件名交给调用方，在块内完成观察或写入。
    4. 块正常结束后再按路径打开一次根（核对根未被替换），并逐段复核“按名字看到的对象”仍是
       已打开的那个目录。这一步发现的是块执行期间父目录被改名或替换；此时文件效果可能已经发生，
       调用方按异常处理（发布时转入核对）。
    整个过程打开的描述符在退出时全部关闭。

    Args:
        workspace: 以写目标策略（`patch_targets=True`）打开的Workspace，提供根目录与路径校验。
        path: 成员的相对路径，使用正斜杠分隔。
        create_missing: 为真时补建缺失的父目录段（仅新建文件的成员）；为假时缺失段使`_parent`
            抛出`_MissingParent`。

    Yields:
        `(末级父目录描述符, 成员文件名)`；描述符由本函数关闭，调用方不得在块外使用。

    Raises:
        KernelError: `delivery_path_denied`路径只有根目录；`delivery_source_changed`某段在打开前后
            身份不同、跨设备，或块结束后父目录链已被替换；`delivery_storage_unavailable`补建目录失败。
        ReadToolError: 路径被Workspace策略拒绝（`path_denied`）、某段是符号链接或不是目录
            （`path_denied`、`wrong_file_type`）、根目录已被替换（`workspace_changed`）。
        _MissingParent: `create_missing`为假且某段不存在。
        OSError: 其他系统调用失败时原样传出。
    """
    parts = workspace.parts(path)
    if not parts:
        raise KernelError("delivery_path_denied", "Workspace事务不能写根目录")
    with ExitStack() as stack:
        descriptor = workspace._current_root()
        stack.callback(os.close, descriptor)
        # 父目录链必须与根在同一设备上；跨设备说明中途有挂载点，不允许写到别的文件系统。
        root_device = os.fstat(descriptor).st_dev
        # 已固定的每一段：(上级目录描述符, 段名, 本段描述符)，供块结束后逐段复核。
        links: list[tuple[int, str, int]] = []
        # 本次补建的目录：(上级目录描述符, 目录名)，失败时由深到浅删除。
        created: list[tuple[int, str]] = []
        try:
            # 第2步：逐段固定父目录链。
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
            # 第3步：交给调用方在末级父目录里观察或写入。
            yield descriptor, parts[-1]
            # 第4步：确认根未被替换，再逐段确认按名字看到的仍是已打开的目录。
            os.close(workspace._current_root())
            for parent, component, child in links:
                current = os.stat(component, dir_fd=parent, follow_symlinks=False)
                if identity(current) != identity(os.fstat(child)):
                    raise KernelError("delivery_source_changed", "Workspace事务父目录已经变化")
        except BaseException:
            # 任何失败（含取消与块内异常）都只删除本次补建且仍为空的目录；
            # 已写入文件的目录非空，保留。
            _remove_empty_directories(created)
            raise


def _make_directory(parent: int, name: str, created: list[tuple[int, str]]) -> None:
    """补建一个父目录并落盘目录项；权限不超过0755，仍受进程umask收窄。

    mkdir一成功就登记，落盘失败时调用方的清理也能删除这个目录。`os.mkdir`带`dir_fd`在已固定的
    上级目录里创建，不经过按路径解析，所以上级目录被换成符号链接也不会把目录建到Workspace外。

    Args:
        parent: 已固定的上级目录描述符。
        name: 要创建的目录名（单个路径段）。
        created: 本次补建目录的登记表；创建成功后追加`(parent, name)`，由调用方在失败时清理。

    Raises:
        KernelError: `delivery_storage_unavailable`，创建目录或`fsync`上级目录失败（包括同名对象
            已被别的进程创建）。创建成功而`fsync`失败时目录已登记在`created`里。
    """
    try:
        os.mkdir(name, 0o755, dir_fd=parent)
        created.append((parent, name))
        os.fsync(parent)
    except OSError:
        raise KernelError("delivery_storage_unavailable", "Workspace事务父目录创建失败") from None


def _remove_empty_directories(directories: list[tuple[int, str]]) -> None:
    """由深到浅删除仍为空的目录；rmdir对非空目录和符号链接都会失败，失败即保留。

    遇到第一个删除失败的目录就停止：较深的目录删不掉时，它的上级必然非空，不再尝试。
    删除失败不抛异常，调用方原有的异常照常传出；留下的空目录不影响事务记录。

    Args:
        directories: 按创建顺序（由浅到深）登记的`(上级目录描述符, 目录名)`；描述符须仍然打开。
    """
    for parent, name in reversed(directories):
        try:
            os.rmdir(name, dir_fd=parent)
            os.fsync(parent)
        except OSError:
            return


def _observe(
    root: Path, path: str, *, source: WorkspaceSnapshot | WorkspaceSnapshotV2 | None = None
) -> WorkspaceFileVersion:
    """观察一个成员在磁盘上的当前版本；父目录链上有缺失段时视为文件不存在。

    Windows上交给`observe_windows_file`（绑定原快照的Root身份）；POSIX上以写目标策略打开
    Workspace，经`_parent`固定父目录链后由`_observe_at`读取。只读，不写任何文件。

    Args:
        root: Workspace根目录。
        path: 成员的相对路径。
        source: 计划的来源快照；Windows端口用它核对Root身份，POSIX端口不使用。`None`表示不核对。

    Returns:
        成员的当前版本：不存在（含父目录缺失）为`absent`，普通文件为正文SHA-256、大小与真实权限。

    Raises:
        KernelError: `delivery_observation_failed`，POSIX上出现其他`OSError`或`ValueError`；
            `delivery_source_changed`、`delivery_plan_limit`见`_observe_at`与`_parent`；
            Windows端口的错误见`observe_windows_file`。
        ReadToolError: POSIX上路径被策略拒绝、父目录段是符号链接或非目录、成员是符号链接、
            硬链接或特殊文件、根已被替换时原样传出。
    """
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
    """只观察原平台的全部成员；Windows逐成员绑定原Root，不执行恢复写入。

    Args:
        record: 要核对的事务记录。
        root: Workspace根目录。

    Returns:
        每个成员的当前版本，按计划顺序排列，长度等于成员数。

    Raises:
        KernelError: `delivery_platform_unsupported`计划平台与本机不同；任一成员观察失败的
            错误见`_observe`（遇到第一个失败即停止）。
    """

    _assert_platform(record.plan.source)
    return tuple(
        _observe(root, item.path, source=record.plan.source) for item in record.plan.mutations
    )


def same_file_version(observed: WorkspaceFileVersion, recorded: WorkspaceFileVersion) -> bool:
    """按字段比较观察结果与记录：观察总是给出真实权限，记录可能属于任一代际。

    观察结果是保留权限代际的`WorkspaceFileVersionV2`，记录可能是原代际`WorkspaceFileVersion`；
    两个类不同，不能直接用`==`，所以逐个比较存在性、SHA-256、大小与权限四个字段。

    Args:
        observed: 磁盘上的观察结果。
        recorded: 计划记录的前像或后像。

    Returns:
        四个字段全部相同时为`True`，否则为`False`。
    """
    return (observed.presence, observed.sha256, observed.size, observed.mode) == (
        recorded.presence,
        recorded.sha256,
        recorded.size,
        recorded.mode,
    )


def _observe_at(parent: int, name: str) -> WorkspaceFileVersion:
    """观察磁盘上的真实状态（含0644/0755以外的普通权限）；特殊位文件拒绝。

    流程：
    1. 不跟随链接`stat`成员；不存在时返回`absent`。
    2. 要求是单链接普通文件（拒绝符号链接、硬链接、目录与特殊文件），再以`O_NOFOLLOW`打开；
       打开后的身份必须与第1步相同，防止检查与打开之间被替换成别的对象。
    3. 最多读入 8 MiB + 1 字节；超过 8 MiB 拒绝。
    4. 读完后再`fstat`：修订状态（身份、权限、链接数、大小、修改/变更时间）必须与打开时相同，
       且读到的字节数等于文件大小，否则说明读取期间文件被改写。
    5. 返回正文SHA-256、大小与真实权限；带setuid/setgid/sticky位的文件由
       `observed_permission_mode`拒绝。

    Args:
        parent: 已固定的父目录描述符。
        name: 成员文件名（单个路径段）。

    Returns:
        `absent`版本，或普通文件的SHA-256、大小（字节）与权限位。

    Raises:
        KernelError: `delivery_source_changed`打开前后或读取期间对象变化；`delivery_plan_limit`
            文件超过 8 MiB；`delivery_metadata_unsupported`文件带setuid、setgid或sticky位。
        ReadToolError: 成员是符号链接、硬链接（`path_denied`）或不是普通文件（`wrong_file_type`）。
        OSError: `stat`（不存在除外）、`open`、`read`失败时原样传出，由调用方转换。
    """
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
        # 多读1字节用来判断是否超过 8 MiB 上限，而不必读完整个大文件。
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

    流程（POSIX）：
    1. 以写目标策略打开Workspace；新建文件的成员（前像`absent`）补建缺失的父目录。
    2. 在固定的父目录里观察成员，必须等于前像，否则抛出`delivery_source_changed`，不写入。
    3. 后像为`absent`时`unlink`并`fsync`父目录后返回。
    4. 否则从Store读出后像正文，经`_replace_member_file`写临时文件并原子替换。
    5. 退出`_parent`时复核父目录链；失败时删除本次补建且仍为空的目录。
    第2步观察与第3、4步提交之间不是内核级原子比较交换：不遵守租约协议的外部写者在这个窗口里
    改动成员，可能被覆盖或删除（见模块文档“精确竞态边界”）。

    Args:
        store: 读取后像正文Blob的Store；Windows端口还从中加载记录以取得来源快照。
        root: Workspace根目录。
        transaction_id: 事务ID，用于临时文件名（`.harnessix-<事务ID>-<下标>-<随机>.tmp`）。
        index: 成员在计划中的下标。
        mutation: 要提交的成员。

    Raises:
        KernelError: `delivery_source_changed`提交前成员已不是前像或父目录链被替换；
            `delivery_record_invalid`后像缺少摘要或权限；`delivery_storage_unavailable`补建目录、
            写临时文件或替换失败；读取Blob的错误见`SQLiteWorkspaceTransactionStore.blob`；
            Windows端口的错误见`apply_windows_mutation`。
        ReadToolError: 路径被策略拒绝、父目录或成员类型不符、根已被替换时原样传出。
        OSError: 删除分支的`unlink`/`fsync`失败、以及观察时的其他系统调用失败不转换，原样传出。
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

    `O_EXCL`保证临时文件是本次新建的对象，不会写进别人预先放好的同名文件或符号链接；
    临时文件与成员在同一目录，`os.replace`因此是同一文件系统内的原子改名，读者只会看到
    完整的旧文件或完整的新文件。进程在替换前硬退出时临时文件会留在父目录里，恢复不清理它。

    Args:
        parent: 已固定的父目录描述符。
        name: 成员文件名。
        temporary: 临时文件名，与成员在同一目录，由调用方生成且含随机部分。
        body: 后像的完整正文。
        mode: 后像的权限位（0～0o777），写完后用`fchmod`设置。
        expected_before: 成员的前像；替换前最后一次观察必须等于它。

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
    """复核执行资格并最多提交一个Workspace事务成员。

    流程：
    1. `_prepare_publication`复核批准、平台、终态与租约，必要时复核快照或先核对；
       事务已是`published`时直接返回。
    2. 取游标处的成员，再次确认租约，观察它的当前版本。
    3. 当前已是后像（例如上次写完但没来得及记账）：只把游标前移一位，不写文件。
    4. 当前既不是前像也不是后像：记录转为`diverged`（`delivery_source_changed`）并抛出同一错误码。
    5. 当前是前像：调用`_apply`写入。`_apply`抛出`KernelError`时先`reconcile`一次：
       核对证明全部成员已是后像则返回`published`记录，否则保留核对得出的记录并重新抛出原错误。
    6. 写入后重新观察：不是后像时记录转为`unknown`（`delivery_effect_unknown`）并抛出同一错误码；
       是后像时游标前移一位。
    7. 游标到达成员数时记录转为`published`。

    Args:
        runtime: 提供Store与租约Store的运行时。
        transaction_id: 事务ID。
        root: Workspace根目录。
        approval_fingerprint: 被批准的计划指纹。
        lease: 调用方持有的Workspace租约。
        checkpoint: 取消与期限检查，由`_prepare_publication`调用。

    Returns:
        推进了一个成员后的记录，或全部完成后的`published`记录。

    Raises:
        KernelError: 见`WorkspaceTransactionRuntime.publish_next`。
        ReadToolError: 观察或写入时路径被策略拒绝、类型不符或根已替换；这种失败不触发第5步的核对。
        OSError: `_apply`里未转换的系统调用失败；同样不触发第5步的核对，记录停在`publishing`。
    """

    # 第1步：复核执行资格，必要时进入publishing或从interrupted续发。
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
    # 第2步：游标指向下一个未确认的成员；写之前再确认一次租约并观察磁盘。
    index = record.cursor
    mutation = record.plan.mutations[index]
    runtime._assert_lease(record, lease)
    current = _observe(Path(root), mutation.path, source=record.plan.source)
    if same_file_version(current, mutation.after):
        # 第3步：已是后像，只记账。
        record = runtime._advance(record, "publishing", index + 1)
    elif not same_file_version(current, mutation.before):
        # 第4步：第三方内容，不覆盖，记为diverged。
        diverged = runtime._advance(record, "diverged", index, error_code="delivery_source_changed")
        raise KernelError(
            "delivery_source_changed",
            f"Workspace事务路径已经漂移：{mutation.path}；状态={diverged.state}",
        )
    else:
        # 第5步：是前像，写入；失败时先核对，核对证明全部完成才算成功。
        try:
            _apply(runtime._store, Path(root), transaction_id, index, mutation)
            _fault(f"effect_applied:{index}")
        except KernelError:
            reconciled = runtime.reconcile(transaction_id, root)
            if reconciled.state == "published":
                return reconciled
            raise
        # 第6步：写入后必须观察到后像，才前移游标。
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
    # 第7步：最后一个成员确认后整笔事务转为published。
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
    """复核批准、平台、租约和可恢复状态，但不提交文件成员。

    流程：
    1. 加载记录（前后各调用一次`checkpoint`）。
    2. 批准指纹必须等于计划指纹：防止用别的计划的批准发布这一笔事务。
    3. 计划平台必须是本机平台：POSIX历史不能落到Windows端口，反之亦然。
    4. 已`published`直接返回；`diverged`或`unknown`拒绝，这两种终态只能人工处置。
    5. 租约必须属于来源Workspace且仍然有效。
    6. `prepared`：完整复核来源快照（第2代快照经Store读取父目录历史），通过后转为
       `publishing`、游标0。快照不符时抛出复核函数的错误，记录保持`prepared`。
    7. `publishing`或`interrupted`：先`reconcile`；全部已是后像则返回`published`；只有核对结论为
       `interrupted`才能以原游标转回`publishing`，其余抛出`delivery_not_executable`。
    8. 游标已等于成员数（例如零个剩余成员）时直接转为`published`。

    Args:
        runtime: 提供Store与租约Store的运行时。
        transaction_id: 事务ID。
        root: Workspace根目录。
        approval_fingerprint: 被批准的计划指纹。
        lease: 调用方持有的Workspace租约。
        checkpoint: 取消与期限检查；第2代快照复核期间也会调用。

    Returns:
        可以继续提交成员的`publishing`记录，或`published`记录。

    Raises:
        KernelError: `delivery_approval_mismatch`、`delivery_platform_unsupported`、
            `delivery_not_executable`、`workspace_lease_lost`；快照复核失败的错误（如
            `execution_plan_stale`）见`verify_workspace_snapshot`与`verify_workspace_snapshot_v2`；
            核对与保存的错误见`reconcile`与`_advance`。
    """

    # 第1步：加载记录。
    checkpoint()
    record = runtime._store.load(transaction_id)
    checkpoint()
    # 第2–4步：批准、平台与终态。
    if approval_fingerprint != record.plan.fingerprint:
        raise KernelError("delivery_approval_mismatch", "Workspace事务批准指纹不匹配")
    _assert_platform(record.plan.source)
    if record.state == "published":
        return record
    if record.state in {"diverged", "unknown"}:
        raise KernelError("delivery_not_executable", "Workspace事务已处于不可执行终态")
    # 第5步：租约。
    runtime._assert_lease(record, lease)
    if record.state == "prepared":
        # 第6步：首次发布前复核来源快照。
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
        # 第7步：续发前先按磁盘核对进度。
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
    """跨宿主历史不能落入另一平台的观察/执行端口，也不能据此追认效果。

    本机平台按`os.name`判定：`nt`为`windows`，`posix`为`posix`，其他取值一律拒绝。

    Args:
        source: 计划的来源快照，取它的`platform`字段。

    Raises:
        KernelError: `delivery_platform_unsupported`，本机既不是POSIX也不是Windows，
            或与计划平台不同。
    """

    native_platform = "windows" if os.name == "nt" else "posix"
    if os.name not in {"posix", "nt"} or source.platform != native_platform:
        raise KernelError(
            "delivery_platform_unsupported", "Workspace事务来源平台与本机安全写端口不一致"
        )
