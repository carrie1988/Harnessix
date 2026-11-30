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
from harnessix.product_config.state_backup.contracts import PROCESS_DATABASE
from harnessix.product_config.state_backup.files import PrivateStateTree, file_digest, read_small
from harnessix.session.maintenance_io import MaintenanceIOControl
from harnessix.sqlite_database import readonly_database
from harnessix.thread.models import Thread, ToolResultContent, TrustedActionApprovalRequestContent
from harnessix.trusted_actions.store import SQLiteActionAuditStore

# 只读Reader每执行这么多条SQLite虚拟机指令调用一次`control.interrupt`，长查询也能被取消或超时打断。
_PROGRESS_HANDLER_INSTRUCTION_COUNT = 1000
# Workspace事务库的Blob目录；Blob文件名就是内容的SHA-256。
_BLOB_PREFIX = "workspace-transactions/blobs/"
# 进程Owner的运行目录：`process-owner/runs/<进程ID>/`下是回执与两份输出。
_OWNER_RUNS_PREFIX = "process-owner/runs/"
_OWNER_RUN_FILES = ("receipt.json", "stdout.bin", "stderr.bin")


def _invalid_state_error() -> KernelError:
    """构造备份状态核验的统一错误（`product_backup_state_invalid`），不说明具体是哪一项。"""
    return KernelError("product_backup_state_invalid", "产品备份Schema、原来源或跨Store事实不完整")


def _validate_config_store(tree: PrivateStateTree, control: MaintenanceIOControl) -> None:
    """用配置库的只读Reader加载全部快照与各类记录；任何一条读不出来即失败。"""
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
    """每个执行计划都能完整加载、与索引列一致，已有的审批记录绑定的是该计划的指纹。"""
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
    """每条Route的事件可读、执行计划与计划库一致；Route与Thread之间的引用两个方向都闭合。

    Thread引用的Route必须存在；产品内置来源（`harnessix.product`）的Route必须被某个Thread引用。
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
    """包含归档Thread和Fork继承项目，不仅检查当前活动Turn。"""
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
    """清单里的每个Blob不超过事务文件上限，文件名就是它内容的SHA-256。"""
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
    """一个事务的事件序号从0连续、内容属于这个事务，事件引用的每个Blob都在清单里且相符。"""
    rows = store._db.execute(
        "SELECT sequence,state,payload FROM workspace_transaction_events "
        "WHERE transaction_id=? ORDER BY sequence",
        (identity,),
    )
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
            _require_listed_blob(tree, paths, control, size=reference.size, sha256=reference.sha256)


def _validate_mutation_blobs(
    record: WorkspaceTransactionRecord,
    tree: PrivateStateTree,
    paths: tuple[str, ...],
    control: MaintenanceIOControl,
) -> None:
    """事务计划里每个变更前后的文件版本，其内容Blob都在清单里，大小与摘要相符。"""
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
    """被引用的Blob必须在受管清单里，且实际大小与摘要等于引用记载的值；否则抛出状态无效。"""
    path = _BLOB_PREFIX + sha256
    if path not in paths or file_digest(tree, path, control) != (size, sha256):
        raise _invalid_state_error()


def _inventory_reader(
    store: SQLiteWorkspaceTransactionStore,
    tree: PrivateStateTree,
    paths: tuple[str, ...],
    control: MaintenanceIOControl,
) -> Callable[[str], bytes]:
    """复用正式CAS及完整Reader；独立Execution／Route也必须逐件属于原清单。"""
    inventory = frozenset(paths)

    def read_blob(digest: str) -> bytes:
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
    """核对Workspace租约表各行的形状；仍有持有者且未过期的租约说明产品没有停，拒绝。"""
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
    """Workspace租约表的一行是否形状正确。

    要求Workspace标识是64位小写十六进制，令牌是正整数，到期与更新时间是有限数，持有者为空
    或是1到128个字符的文本。按列的顺序逐项判断，前一项不成立时不再看后面的列。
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
    """核对进程租约库（存在时）。

    不能有活动租约；每条租约绑定的执行计划指纹一致、事件序号连续；带Owner身份的租约必须
    有齐全的回执与输出文件。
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
    """逐条加载进程租约，核对它绑定的执行计划指纹与事件序列；返回按进程ID索引的租约。"""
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
    """一条进程租约的事件序号从0连续，状态与索引列一致，且都属于这个进程。"""
    rows = store._db.execute(
        "SELECT sequence,state,payload FROM process_lease_events "
        "WHERE process_id=? ORDER BY sequence",
        (identity,),
    )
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
    """带Owner身份的租约，其运行目录下的回执与两份输出文件都必须在受管清单里。"""
    listed = set(paths)
    for identity, lease in leases.items():
        if lease.owner_identity is None:
            continue
        prefix = _OWNER_RUNS_PREFIX + identity + "/"
        required = {prefix + name for name in _OWNER_RUN_FILES}
        if not required <= listed:
            raise _invalid_state_error()


def _validate_process_files(
    tree: PrivateStateTree,
    paths: tuple[str, ...],
    leases: dict[str, ProcessLease],
    control: MaintenanceIOControl,
) -> None:
    """仅验原Receipt MAC和原输出；不查PID、不协调Owner、不杀进程。"""
    for path in paths:
        if not path.startswith(_OWNER_RUNS_PREFIX):
            continue
        identity = path.split("/")[2]
        linked_lease = leases.get(identity)
        if linked_lease is None:
            raise _invalid_state_error()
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
