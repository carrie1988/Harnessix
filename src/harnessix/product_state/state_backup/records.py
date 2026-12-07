"""完整备份的跨Store只读核验；复用正式Reader，不装配Router、Supervisor或Executor。"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from contextlib import closing
from typing import Any
from uuid import UUID

from harnessix.delivery.contracts import MAX_TRANSACTION_FILE_BYTES, WorkspaceTransactionRecord
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.execution.store import SQLiteExecutionPlanStore
from harnessix.processes.owner_receipt import (
    MAX_OWNER_RECEIPT_BYTES,
    parse_owner_receipt,
    verify_owner_receipt,
)
from harnessix.processes.supervision_contracts import ProcessLease
from harnessix.processes.supervision_store import SQLiteProcessLeaseStore
from harnessix.product_config.action_store import SQLiteProductRuntimeConfigStore
from harnessix.product_state.state_backup.contracts import PROCESS_DATABASE
from harnessix.product_state.state_backup.files import PrivateStateTree, file_digest, read_small
from harnessix.session.maintenance_io import MaintenanceIOControl
from harnessix.sqlite_database import readonly_database
from harnessix.thread.models import Thread, ToolResultContent, TrustedActionApprovalRequestContent
from harnessix.trusted_actions.store import SQLiteActionAuditStore

# 只读Reader每执行 1000 条SQLite虚拟机指令调用一次`control.interrupt`：单条长查询执行期间，
# 取消与期限也能及时生效。
_PROGRESS_HANDLER_INSTRUCTION_COUNT = 1000
# Workspace事务库的Blob目录（树内相对路径前缀）；每个Blob的文件名是其内容的SHA-256。
_BLOB_PREFIX = "workspace-transactions/blobs/"
# Process Owner的运行目录前缀，以及`process-owner/runs/<进程ID>/`下必须齐全的三个文件：
# 回执、标准输出与标准错误。
_OWNER_RUNS_PREFIX = "process-owner/runs/"
_OWNER_RUN_FILES = ("receipt.json", "stdout.bin", "stderr.bin")  # 每次运行必须齐全的文件名


def _invalid_state_error() -> KernelError:
    """构造备份状态核验的统一错误`product_backup_state_invalid`；消息不说明是哪一项核验失败。

    Returns:
        错误码为`product_backup_state_invalid`的`KernelError`，由调用方抛出。
    """
    return KernelError("product_backup_state_invalid", "产品备份Schema、原来源或跨Store事实不完整")


def _validate_config_store(tree: PrivateStateTree, control: MaintenanceIOControl) -> None:
    """用配置库的只读Reader加载全部快照与各类记录；任何一条读不出来即失败。

    加载的内容：全部模型配置快照与Action配置快照，活动配置与活动Action配置，配置审计链、
    Action配置审计链、Fallback链，以及Action恢复报告与恢复扫描记录。

    Args:
        tree: 要核验的状态树。
        control: 期限与取消的检查点。

    Raises:
        KernelError: 配置库Reader加载或校验记录失败时抛出的错误。
    """
    with SQLiteProductRuntimeConfigStore(tree.path / "product-config.db", read_only=True) as store:
        store._db.set_progress_handler(control.interrupt, _PROGRESS_HANDLER_INSTRUCTION_COUNT)
        for (digest,) in store._db.execute("SELECT config_sha256 FROM product_config_snapshots"):
            control.checkpoint()
            store.load_snapshot(digest)
        for (digest,) in store._db.execute(
            "SELECT config_sha256 FROM product_action_config_snapshots"
        ):
            control.checkpoint()
            store.load_action_snapshot(digest)
        store.active()
        store.active_action()
        store.config_events()
        store.action_config_events()
        store.fallback_events()
        store.action_recovery_reports()
        store.action_recovery_scans()


def _validate_plans_and_routes(
    tree: PrivateStateTree,
    threads: tuple[Thread, ...],
    paths: tuple[str, ...],
    control: MaintenanceIOControl,
) -> None:
    """核对执行计划库与Action审计库，以及它们与Thread之间的引用。

    每个执行计划都能完整加载且与索引列一致，审批记录绑定的是该计划的指纹；每条Route里的
    执行计划与计划库里的相同。Thread引用的Route必须存在；产品内置来源的Route必须被某个
    Thread引用。

    Args:
        tree: 要核验的状态树。
        threads: 已通过来源认证的全部Thread。
        paths: 状态树的受管文件清单（树内相对路径）；被引用的Blob与进程文件必须在其中。
        control: 期限与取消的检查点。

    Raises:
        KernelError: `product_backup_state_invalid`，引用不一致；以及各Reader的错误。
    """
    with (
        SQLiteWorkspaceTransactionStore(
            tree.path / "workspace-transactions", read_only=True, checkpoint=control.checkpoint
        ) as workspace,
        SQLiteExecutionPlanStore(
            tree.path / "execution-plans.db",
            read_only=True,
            read_blob=_inventory_reader(workspace, tree, paths, control),
            checkpoint=control.checkpoint,
        ) as plans,
        SQLiteActionAuditStore(
            tree.path / "action-audit.db",
            read_only=True,
            read_blob=_inventory_reader(workspace, tree, paths, control),
            checkpoint=control.checkpoint,
        ) as audit,
    ):
        plans._db.set_progress_handler(control.interrupt, _PROGRESS_HANDLER_INSTRUCTION_COUNT)
        audit._db.set_progress_handler(control.interrupt, _PROGRESS_HANDLER_INSTRUCTION_COUNT)
        _validate_execution_plans(plans, control)
        _validate_routes(audit, plans, threads, control)


def _validate_execution_plans(
    plans: SQLiteExecutionPlanStore, control: MaintenanceIOControl
) -> None:
    """校验执行计划库：每个计划都能完整加载且与索引列一致，审批记录绑定的是该计划的指纹。

    索引列（`plan_id`、`fingerprint`、`workspace_id`、`workspace_revision`）与加载出的计划不同，
    或某个计划的审批记录指向另一个指纹时，抛出`product_backup_state_invalid`。

    Args:
        plans: 以只读方式打开的执行计划库。
        control: 期限与取消的检查点。
    """
    for row in plans._db.execute(
        "SELECT plan_id,fingerprint,workspace_id,workspace_revision FROM execution_plans"
    ):
        control.checkpoint()
        plan = plans.load_plan(UUID(row[0]))
        loaded_columns = (
            str(plan.plan_id),
            plan.fingerprint,
            plan.workspace.workspace_id,
            plan.workspace.revision,
        )
        if row != loaded_columns:
            raise _invalid_state_error()
        approval = plans.load_approval(plan.plan_id)
        if approval is not None and approval.plan_fingerprint != plan.fingerprint:
            raise _invalid_state_error()


def _validate_routes(
    audit: SQLiteActionAuditStore,
    plans: SQLiteExecutionPlanStore,
    threads: tuple[Thread, ...],
    control: MaintenanceIOControl,
) -> None:
    """校验Action审计库中的Route，以及Route与Thread之间两个方向的引用。

    要求：每条Route的审计事件都能读出；Route里的执行计划与计划库里的完全相同；Thread引用的每个
    计划都有Route；产品内置来源（`binding.source == "builtin"`且`source_id == "harnessix.product"`）
    的每条Route都被某个Thread引用。任一项不成立时抛出`product_backup_state_invalid`。

    Args:
        audit: 以只读方式打开的Action审计库。
        plans: 以只读方式打开的执行计划库。
        threads: 已通过来源认证的全部Thread。
        control: 期限与取消的检查点。
    """
    routes = audit.routes()
    route_ids = {route.plan.execution.plan_id for route in routes}
    for route in routes:
        control.checkpoint()
        audit.events(route.plan.execution.plan_id)
        if plans.load_plan(route.plan.execution.plan_id) != route.plan.execution:
            raise _invalid_state_error()
    audit.operations()
    referenced = _thread_route_ids(threads)
    product_routes = {
        route.plan.execution.plan_id
        for route in routes
        if route.plan.binding.source == "builtin"
        and route.plan.binding.source_id == "harnessix.product"
    }
    if not referenced <= route_ids or not product_routes <= referenced:
        raise _invalid_state_error()


def _thread_route_ids(threads: tuple[Thread, ...]) -> set[UUID]:
    """收集全部Thread引用的执行计划标识，包含归档Thread和Fork继承的Item，不只看当前活动Turn。

    引用来自两类Item：Trusted Action审批请求，以及带Trusted Action结果的工具结果。

    Args:
        threads: 已通过来源认证的全部Thread。

    Returns:
        被引用的执行计划标识集合。
    """
    referenced = set()
    for thread in threads:
        collections = [turn.items for turn in thread.turns]
        if thread.fork_snapshot is not None:
            collections.append(thread.fork_snapshot.items)
        for items in collections:
            for item in items:
                content = item.content
                if isinstance(content, TrustedActionApprovalRequestContent):
                    referenced.add(content.plan_id)
                elif isinstance(content, ToolResultContent) and content.trusted_action is not None:
                    referenced.add(content.trusted_action.plan_id)
    return referenced


def _validate_delivery_store(
    tree: PrivateStateTree, paths: tuple[str, ...], control: MaintenanceIOControl
) -> None:
    """核对Workspace事务库与Blob。

    Blob的文件名就是它的SHA-256；每个事务的事件序号连续、内容与事务一致；事件与变更引用
    的每个Blob都在清单里，大小与摘要相符。

    Args:
        tree: 要核验的状态树。
        paths: 状态树的受管文件清单（树内相对路径）；被引用的Blob与进程文件必须在其中。
        control: 期限与取消的检查点。

    Raises:
        KernelError: `product_backup_state_invalid`，Blob或事务记录不一致；以及事务库Reader的错误。
    """
    _validate_blob_names(tree, paths, control)
    with SQLiteWorkspaceTransactionStore(
        tree.path / "workspace-transactions", read_only=True, checkpoint=control.checkpoint
    ) as store:
        store._db.set_progress_handler(control.interrupt, _PROGRESS_HANDLER_INSTRUCTION_COUNT)
        for (identity,) in store._db.execute("SELECT transaction_id FROM workspace_transactions"):
            control.checkpoint()
            record = store.load(UUID(identity))
            _validate_transaction_events(store, identity, record, tree, paths, control)
            _validate_mutation_blobs(record, tree, paths, control)


def _validate_blob_names(
    tree: PrivateStateTree, paths: tuple[str, ...], control: MaintenanceIOControl
) -> None:
    """校验清单里的每个Blob：大小不超过`MAX_TRANSACTION_FILE_BYTES`，文件名等于内容的SHA-256。

    Args:
        tree: 要核验的状态树。
        paths: 状态树的受管文件清单（树内相对路径）；被引用的Blob与进程文件必须在其中。
        control: 期限与取消的检查点。

    Raises:
        KernelError: `product_backup_state_invalid`，某个Blob超限或文件名与内容摘要不同。
    """
    for path in paths:
        if not path.startswith(_BLOB_PREFIX):
            continue
        size, digest = file_digest(tree, path, control)
        if size > MAX_TRANSACTION_FILE_BYTES or digest != path.rsplit("/", 1)[1]:
            raise _invalid_state_error()


def _validate_transaction_events(
    store: SQLiteWorkspaceTransactionStore,
    identity: str,
    record: WorkspaceTransactionRecord,
    tree: PrivateStateTree,
    paths: tuple[str, ...],
    control: MaintenanceIOControl,
) -> None:
    """校验一个Workspace事务的事件序列，以及事件引用的Blob。

    要求：事件按序号排列时，第`n`个事件的索引列序号与正文序号都等于`n`（从 0 开始，不跳号），
    状态与索引列相同，计划与事务标识都与事务记录相同；每个事件引用的Blob都满足
    `_require_listed_blob`。任一项不成立时抛出`product_backup_state_invalid`。

    Args:
        store: 以只读方式打开的Workspace事务库。
        identity: 事务标识的文本形式（索引列的原值）。
        record: 已加载的事务记录。
        tree: 要核验的状态树。
        paths: 状态树的受管文件清单（树内相对路径）；被引用的Blob与进程文件必须在其中。
        control: 期限与取消的检查点。
    """
    query = (
        "SELECT sequence,state,payload FROM workspace_transaction_events "
        "WHERE transaction_id=? ORDER BY sequence"
    )
    # 循环体抛错时，没关的游标会随异常的调用栈存活并占着数据库文件；Windows上备份失败后的
    # 临时副本因此删不掉。所以游标随with关闭。
    with closing(store._db.execute(query, (identity,))) as rows:
        for index, (sequence, state, payload) in enumerate(rows):
            control.checkpoint()
            decoded = store.decode_payload(payload)
            event = decoded.record
            is_consistent_event = (
                sequence == index
                and event.sequence == index
                and event.state == state
                and event.plan == record.plan
                and event.transaction_id == record.transaction_id
            )
            if not is_consistent_event:
                raise _invalid_state_error()
            for reference in decoded.references:
                _require_listed_blob(
                    tree, paths, control, size=reference.size, sha256=reference.sha256
                )


def _validate_mutation_blobs(
    record: WorkspaceTransactionRecord,
    tree: PrivateStateTree,
    paths: tuple[str, ...],
    control: MaintenanceIOControl,
) -> None:
    """校验事务计划里每个变更前后的文件版本：存在的版本（`presence == "file"`）其内容Blob都满足
    `_require_listed_blob`；版本为“不存在”时没有Blob，不检查。

    Args:
        record: 已加载的事务记录。
        tree: 要核验的状态树。
        paths: 状态树的受管文件清单（树内相对路径）；被引用的Blob与进程文件必须在其中。
        control: 期限与取消的检查点。
    """
    for mutation in record.plan.mutations:
        for version in (mutation.before, mutation.after):
            if version.presence != "file":
                continue
            assert version.sha256 is not None
            _require_listed_blob(tree, paths, control, size=version.size, sha256=version.sha256)


def _require_listed_blob(
    tree: PrivateStateTree,
    paths: tuple[str, ...],
    control: MaintenanceIOControl,
    *,
    size: int,
    sha256: str,
) -> None:
    """要求被引用的Blob在受管清单`paths`里，且实际字节数与SHA-256等于引用记载的值。

    Blob不在清单里时不读取文件；任一项不成立时抛出`product_backup_state_invalid`。

    Args:
        tree: 要核验的状态树。
        paths: 状态树的受管文件清单（树内相对路径）；被引用的Blob与进程文件必须在其中。
        control: 期限与取消的检查点。
        size: 引用记载的字节数。
        sha256: 引用记载的SHA-256，同时是Blob的文件名。
    """
    path = _BLOB_PREFIX + sha256
    if path not in paths or file_digest(tree, path, control) != (size, sha256):
        raise _invalid_state_error()


def _inventory_reader(
    store: SQLiteWorkspaceTransactionStore,
    tree: PrivateStateTree,
    paths: tuple[str, ...],
    control: MaintenanceIOControl,
) -> Callable[[str], bytes]:
    """构造给执行计划库与审计库使用的Blob读取函数，只允许读取受管清单里的Blob。

    复用事务库正式的内容寻址读取（`store.blob`）；执行计划与Route引用的Blob也必须逐个属于原清单，
    且实际字节数与摘要等于读出的内容。

    Args:
        store: 以只读方式打开的Workspace事务库。
        tree: 要核验的状态树。
        paths: 状态树的受管文件清单（树内相对路径）；被引用的Blob与进程文件必须在其中。
        control: 期限与取消的检查点。

    Returns:
        按SHA-256读取Blob正文的函数。
    """
    inventory = frozenset(paths)

    def read_blob(digest: str) -> bytes:
        """按摘要读取一个受管Blob。

        Args:
            digest: Blob内容的SHA-256。

        Returns:
            Blob正文。

        Raises:
            KernelError: `product_backup_state_invalid`，Blob不在清单里、超过
                `MAX_TRANSACTION_FILE_BYTES`，或文件的大小与摘要和读出的内容不符。
        """
        control.checkpoint()
        path = _BLOB_PREFIX + digest
        if path not in inventory:
            raise _invalid_state_error()
        body = store.blob(digest)
        control.checkpoint()
        if len(body) > MAX_TRANSACTION_FILE_BYTES or file_digest(tree, path, control) != (
            len(body),
            digest,
        ):
            raise _invalid_state_error()
        return body

    return read_blob


def _validate_workspace_leases(tree: PrivateStateTree, control: MaintenanceIOControl) -> None:
    """校验Workspace Lease表：每一行形状正确，且没有仍被持有、尚未到期的Lease。

    Args:
        tree: 要核验的状态树。
        control: 期限与取消的检查点。

    Raises:
        KernelError: `product_backup_state_invalid`，某一行形状不对；`product_backup_not_quiet`，
            某个Lease有持有者且到期时间晚于当前时间，说明产品仍在运行。
    """
    with closing(readonly_database(tree.path / "workspace-leases.db")) as database:
        database.set_progress_handler(control.interrupt, _PROGRESS_HANDLER_INSTRUCTION_COUNT)
        for workspace, owner, token, expiry, updated in database.execute(
            "SELECT * FROM workspace_leases"
        ):
            control.checkpoint()
            if not _is_well_formed_lease(workspace, owner, token, expiry, updated):
                raise _invalid_state_error()
            if owner is not None and expiry > utc_now().timestamp():
                raise KernelError("product_backup_not_quiet", "产品状态仍有活跃Workspace租约")


def _is_well_formed_lease(
    workspace: Any, owner: Any, token: Any, expiry: Any, updated: Any
) -> bool:
    """判断Workspace Lease表的一行是否形状正确。

    要求：Workspace标识是 64 个小写十六进制字符；令牌是不小于 1 的整数；到期时间与更新时间是有限
    数（不是NaN或无穷）；持有者为`None`，或是 1 到 128 个字符的文本。按列的顺序逐项判断，前一项
    不成立时不再看后面的列；到期或更新时间不是数值时`math.isfinite`抛出`TypeError`。

    Args:
        workspace: `workspace_id`列的值。
        owner: 持有者列的值；None表示没有持有者。
        token: 令牌列的值。
        expiry: 到期时间列的值（Unix时间戳，单位是秒）。
        updated: 更新时间列的值（Unix时间戳，单位是秒）。

    Returns:
        各列都符合要求时为真。
    """
    return (
        type(workspace) is str
        and re.fullmatch(r"[0-9a-f]{64}", workspace) is not None
        and type(token) is int
        and token >= 1
        and math.isfinite(expiry)
        and math.isfinite(updated)
        and (owner is None or (type(owner) is str and 1 <= len(owner) <= 128))
    )


def _validate_process_store(
    tree: PrivateStateTree, paths: tuple[str, ...], control: MaintenanceIOControl
) -> None:
    """校验Process Lease库；清单里没有`PROCESS_DATABASE`时直接返回。

    步骤：
    1. 仍有活动Lease时抛出`product_backup_not_quiet`；
    2. 逐条加载Lease，核对绑定的执行计划指纹与事件序列（`_load_process_leases`）；
    3. 核对`process-owner/runs/`下每个文件属于某个Lease，回执的MAC有效且不在运行中，输出文件的
       大小与摘要等于Lease记载的值（`_validate_process_files`）；
    4. 带Owner身份的每个Lease，其运行目录下的三个文件都在清单里（`_require_owner_run_files`）。
    第 2 至 4 步的不一致抛出`product_backup_state_invalid`；回执仍为运行中时抛出
    `product_backup_not_quiet`。

    Args:
        tree: 要核验的状态树。
        paths: 状态树的受管文件清单（树内相对路径）；被引用的Blob与进程文件必须在其中。
        control: 期限与取消的检查点。
    """
    if PROCESS_DATABASE not in paths:
        return
    with (
        SQLiteProcessLeaseStore(tree.path / PROCESS_DATABASE, read_only=True) as store,
        SQLiteWorkspaceTransactionStore(
            tree.path / "workspace-transactions", read_only=True, checkpoint=control.checkpoint
        ) as workspace,
        SQLiteExecutionPlanStore(
            tree.path / "execution-plans.db",
            read_only=True,
            read_blob=_inventory_reader(workspace, tree, paths, control),
            checkpoint=control.checkpoint,
        ) as plans,
    ):
        store._db.set_progress_handler(control.interrupt, _PROGRESS_HANDLER_INSTRUCTION_COUNT)
        plans._db.set_progress_handler(control.interrupt, _PROGRESS_HANDLER_INSTRUCTION_COUNT)
        if store.active():
            raise KernelError("product_backup_not_quiet", "产品状态仍有活跃Process租约")
        leases = _load_process_leases(store, plans, control)
        _validate_process_files(tree, paths, leases, control)
        _require_owner_run_files(leases, paths)


def _load_process_leases(
    store: SQLiteProcessLeaseStore, plans: SQLiteExecutionPlanStore, control: MaintenanceIOControl
) -> dict[str, ProcessLease]:
    """逐条加载Process Lease，核对绑定的执行计划指纹与事件序列，返回按进程ID索引的Lease。

    Lease记载的计划指纹与计划库中该计划的指纹不同时抛出`product_backup_state_invalid`。

    Args:
        store: 以只读方式打开的Process Lease库。
        plans: 以只读方式打开的执行计划库。
        control: 期限与取消的检查点。

    Returns:
        进程ID文本到Lease的映射。
    """
    leases = {}
    for (identity,) in store._db.execute("SELECT process_id FROM process_leases"):
        control.checkpoint()
        lease = store.load(UUID(identity))
        if plans.load_plan(lease.plan_id).fingerprint != lease.plan_fingerprint:
            raise _invalid_state_error()
        leases[identity] = lease
        _validate_lease_events(store, identity, control)
    return leases


def _validate_lease_events(
    store: SQLiteProcessLeaseStore, identity: str, control: MaintenanceIOControl
) -> None:
    """校验一个Process Lease的事件序列。

    要求：第`n`个事件的索引列序号与正文序号都等于`n`（从 0 开始，不跳号），状态与索引列相同，
    事件里的进程ID等于`identity`。任一项不成立时抛出`product_backup_state_invalid`。

    Args:
        store: 以只读方式打开的Process Lease库。
        identity: 进程ID的文本形式（索引列的原值）。
        control: 期限与取消的检查点。
    """
    query = (
        "SELECT sequence,state,payload FROM process_lease_events "
        "WHERE process_id=? ORDER BY sequence"
    )
    # 游标随with关闭，原因见`_validate_transaction_events`。
    with closing(store._db.execute(query, (identity,))) as rows:
        for index, (sequence, state, payload) in enumerate(rows):
            control.checkpoint()
            event = ProcessLease.model_validate_json(payload)
            is_consistent_event = (
                sequence == index
                and event.sequence == index
                and event.state == state
                and str(event.process_id) == identity
            )
            if not is_consistent_event:
                raise _invalid_state_error()


def _require_owner_run_files(leases: dict[str, ProcessLease], paths: tuple[str, ...]) -> None:
    """要求每个带Owner身份的Process Lease，其运行目录下的`_OWNER_RUN_FILES`都在受管清单里。

    缺少任何一个文件时抛出`product_backup_state_invalid`；没有Owner身份的Lease不检查。

    Args:
        leases: 进程ID文本到Lease的映射。
        paths: 状态树的受管文件清单。
    """
    listed_paths = set(paths)
    for identity, lease in leases.items():
        if lease.owner_identity is None:
            continue
        prefix = _OWNER_RUNS_PREFIX + identity + "/"
        required_paths = {prefix + name for name in _OWNER_RUN_FILES}
        if not required_paths <= listed_paths:
            raise _invalid_state_error()


def _validate_process_files(
    tree: PrivateStateTree,
    paths: tuple[str, ...],
    leases: dict[str, ProcessLease],
    control: MaintenanceIOControl,
) -> None:
    """核对`process-owner/runs/`下的每个文件：属于某个Lease，回执有效且不在运行中，输出与Lease相符。

    只验原回执的MAC和原输出文件；不查PID、不协调Owner、不杀进程。

    Args:
        tree: 要核验的状态树。
        paths: 状态树的受管文件清单（树内相对路径）；被引用的Blob与进程文件必须在其中。
        leases: 进程ID文本到Lease的映射。
        control: 期限与取消的检查点。

    Raises:
        KernelError: `product_backup_state_invalid`，文件不属于任何Lease或输出的大小与摘要和Lease
            记载的不同；`product_backup_not_quiet`，回执状态为`running`；以及回执解析与MAC
            校验的错误。
    """
    for path in paths:
        if not path.startswith(_OWNER_RUNS_PREFIX):
            continue
        identity = path.split("/")[2]
        linked_lease = leases.get(identity)
        if linked_lease is None:
            raise _invalid_state_error()
        # 回执：MAC必须有效，且进程不在运行中。
        if path.endswith("receipt.json"):
            receipt = parse_owner_receipt(read_small(tree, path, MAX_OWNER_RECEIPT_BYTES))
            verify_owner_receipt(
                receipt,
                owner_token=linked_lease.owner_token,
                process_id=linked_lease.process_id,
                owner_identity=linked_lease.owner_identity,
            )
            if receipt.state == "running":
                raise KernelError("product_backup_not_quiet", "Process原回执仍为运行中")
        # 标准输出与标准错误：大小与摘要必须等于Lease记载的持久化值。
        else:
            observation = (
                linked_lease.stdout if path.endswith("stdout.bin") else linked_lease.stderr
            )
            if file_digest(tree, path, control) != (
                observation.persisted_bytes,
                observation.persisted_sha256,
            ):
                raise _invalid_state_error()


def validate_state_records(
    tree: PrivateStateTree,
    threads: tuple[Thread, ...],
    paths: tuple[str, ...],
    control: MaintenanceIOControl,
) -> None:
    """跨Store只读核验一棵状态树：配置、执行计划与Action审计、Workspace事务、租约、进程。

    各项都用正式Store的只读Reader加载，不装配任何会执行或写入的组件。

    Args:
        tree: 要核验的状态树。
        threads: 已通过来源认证的全部Thread，用来核对它们引用的Route。
        paths: 树里的受管文件清单；被引用的Blob与进程文件必须在其中。
        control: 期限与取消的检查点。

    Raises:
        KernelError: `product_backup_state_invalid`，记录读不出来或交叉引用不一致；
            `product_backup_not_quiet`，仍有未过期的租约或运行中的进程；以及各Reader
            自身抛出的错误。
    """
    _validate_config_store(tree, control)
    _validate_plans_and_routes(tree, threads, paths, control)
    _validate_delivery_store(tree, paths, control)
    _validate_workspace_leases(tree, control)
    _validate_process_store(tree, paths, control)
