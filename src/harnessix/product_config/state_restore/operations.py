"""整体状态恢复与显式结算入口；请求ID先稳定，未知提交不自动重放或创建替代Key。"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.product_config.state_backup.operations import (
    _cleanup_unpublished_candidate,
    _controlled,
    _require_budget,
)
from harnessix.product_config.state_owner.owner import (
    ProductStateOwner,
    product_state_owner,
    state_owner_anchor,
)
from harnessix.product_config.state_restore.contracts import (
    ACTIVE_RESTORE_FILE,
    ProductStateRestoreResult,
    RestoreMode,
)
from harnessix.product_config.state_restore.flow import settle_restore
from harnessix.product_config.state_restore.journal import activate_restore, read_plan, read_result
from harnessix.product_config.state_restore.prepare import prepare_restore, restore_paths
from harnessix.session.maintenance_io import MaintenanceIOControl, run_maintenance_io


@contextmanager
def _restore_errors() -> Iterator[None]:
    """把未归类的IO、SQLite与校验异常收敛为`product_restore_invalid`；`KernelError`原样通过。

    Yields:
        None；上下文内的代码照常执行。

    Raises:
        KernelError: 上下文内抛出的`KernelError`原样抛出；`OSError`、`sqlite3.Error`、
            `ValidationError`、`ValueError`、`RuntimeError`改为`product_restore_invalid`。
    """
    try:
        yield
    except KernelError:
        raise
    except (OSError, sqlite3.Error, ValidationError, ValueError, RuntimeError):
        raise KernelError(
            "product_restore_invalid", "完整产品恢复未完成，请核对原恢复记录"
        ) from None


def _require_ids(*ids: UUID) -> None:
    """要求每个请求或确认ID都是`UUID`对象（不接受字符串或其子类）。

    Args:
        *ids: 要检查的ID。

    Raises:
        KernelError: `product_restore_confirmation_invalid`，某个ID不是`UUID`。
    """
    if any(type(value) is not UUID for value in ids):
        raise KernelError("product_restore_confirmation_invalid", "恢复请求及确认必须使用明确UUID")


def _restore(
    owner: ProductStateOwner,
    backup: Path,
    restore_id: UUID,
    confirm_backup_id: UUID,
    control: MaintenanceIOControl,
    fault: Callable[[str], None],
) -> ProductStateRestoreResult:
    """`restore_product_state`的同步主体。

    同一个`restore_id`已有结果时直接返回它；否则准备候选、写入Journal使计划生效，再按
    计划完成目录切换。

    流程：
    1. 确认没有未决恢复；该请求已有结果时，确认的备份ID相同就返回原结果，不同则以
       `product_restore_id_conflict`拒绝；
    2. 准备候选目录与计划（`prepare_restore`）；
    3. 写入计划与活动指针（`activate_restore`）；这一步失败且活动指针不存在时清理候选目录，
       活动指针已存在时保留候选，恢复保持未决；
    4. 触发`restore.after_intent`，重新读出计划，按`complete`结算（`settle_restore`）。

    Args:
        owner: 已取得的状态目录Owner。
        backup: 备份目录。
        restore_id: 恢复请求ID。
        confirm_backup_id: 调用方确认的备份ID。
        control: 期限与取消的检查点。
        fault: 故障注入钩子，参数是故障点名称；仅测试使用。

    Returns:
        恢复结果。

    Raises:
        KernelError: 各步骤的错误，错误码见`restore_product_state`。
    """
    owner.require_ready(owner.state_root)
    prior = read_result(owner, restore_id)
    if prior is not None:
        if prior.backup_id != confirm_backup_id:
            raise KernelError("product_restore_id_conflict", "恢复请求ID与原备份实例冲突")
        return prior
    plan = prepare_restore(owner, backup, restore_id, confirm_backup_id, control, fault)
    try:
        control.checkpoint()
        activate_restore(owner, plan)
    except BaseException:
        # 指针的Rename可能已经提交；仅在未激活时清理身份仍匹配的自有候选。
        if not os.path.lexists(state_owner_anchor(owner.state_root) / ACTIVE_RESTORE_FILE):
            candidate, _previous = restore_paths(owner, restore_id)
            _cleanup_unpublished_candidate(owner, candidate, plan.candidate_identity, None)
        raise
    fault("restore.after_intent")
    plan, digest = read_plan(owner, restore_id, active=True)
    return settle_restore(owner, plan, digest, "complete", control, fault)


def _recover(
    owner: ProductStateOwner,
    restore_id: UUID,
    mode: RestoreMode,
    control: MaintenanceIOControl,
    fault: Callable[[str], None],
) -> ProductStateRestoreResult:
    """`recover_product_state_restore`的同步主体。

    没有未决恢复时只返回该请求已有的结果；有未决恢复时读出原计划，以`mode`结算。

    Args:
        owner: 已取得的状态目录Owner。
        restore_id: 要结算的恢复请求ID。
        mode: `complete`或`rollback`。
        control: 期限与取消的检查点。
        fault: 故障注入钩子，参数是故障点名称；仅测试使用。

    Returns:
        该请求的结果。

    Raises:
        KernelError: `product_restore_not_pending`，没有未决恢复也没有该请求的结果；
            `product_restore_journal_invalid`，活动指针指向别的请求；以及结算的错误。
    """
    active = os.path.lexists(state_owner_anchor(owner.state_root) / ACTIVE_RESTORE_FILE)
    if not active:
        prior = read_result(owner, restore_id)
        if prior is not None:
            return prior
        raise KernelError("product_restore_not_pending", "原请求没有未决恢复或耐久结果")
    plan, digest = read_plan(owner, restore_id, active=True)
    return settle_restore(owner, plan, digest, mode, control, fault)


async def restore_product_state(
    state_root: Path,
    backup: Path,
    *,
    restore_id: UUID,
    confirm_backup_id: UUID,
    budget_seconds: float = 120.0,
    fault: Callable[[str], None] | None = None,
) -> ProductStateRestoreResult:
    """显式替换完整受管Root；原目录保留，取消后先结算唯一原IO线程再释放Owner。

    步骤：验真备份并复制成状态目录同级的候选目录 → 在锚点写入恢复计划与活动指针 → 把原
    状态目录改名保留为`.harnessix-restore-<restore_id>.previous` → 把候选改名为状态目录 →
    核对新状态 → 写入结果并清除活动指针。写入活动指针之后中断的恢复保持未决，须用
    `recover_product_state_restore`完成或回退。同一个`restore_id`重复调用只返回原结果。

    Args:
        state_root: 产品状态目录。
        backup: 备份目录。
        restore_id: 调用方生成的请求ID，用于幂等，并派生候选与保留目录的名字。
        confirm_backup_id: 必须等于备份清单的`backup_id`，确认恢复的是哪一份备份。
        budget_seconds: 整个操作的期限（秒），大于0且不超过300。
        fault: 故障注入钩子，仅测试使用。

    Returns:
        恢复结果；保留的原状态目录不会被删除。

    Raises:
        KernelError: 常见错误码——`product_restore_confirmation_invalid`、
            `product_restore_confirmation_mismatch`、`product_restore_id_conflict`、
            `product_state_busy`、`product_state_restore_pending`、
            `product_restore_state_changed`、`product_restore_journal_invalid`，以及备份验真
            的各种错误；未归类的IO或校验失败是`product_restore_invalid`。
    """
    _require_budget(budget_seconds)
    _require_ids(restore_id, confirm_backup_id)
    with _restore_errors(), product_state_owner(state_root) as owner:
        return await run_maintenance_io(
            lambda control: _controlled(
                lambda: _restore(
                    owner, backup, restore_id, confirm_backup_id, control, fault or (lambda _: None)
                ),
                control,
            ),
            budget_seconds=budget_seconds,
        )


async def recover_product_state_restore(
    state_root: Path,
    *,
    confirm_restore_id: UUID,
    mode: RestoreMode,
    budget_seconds: float = 120.0,
    fault: Callable[[str], None] | None = None,
) -> ProductStateRestoreResult:
    """沿原耐久计划明确继续或回退；已完成请求只返回原结果，不再切换任何目录。

    Args:
        state_root: 产品状态目录。
        confirm_restore_id: 要结算的恢复请求ID，必须等于活动指针指向的那一次。
        mode: `complete`继续完成恢复，`rollback`回退到恢复前的状态。一旦选择过回退，
            就不能再改为继续。
        budget_seconds: 整个操作的期限（秒），大于0且不超过300。
        fault: 故障注入钩子，仅测试使用。

    Returns:
        该请求的结果。

    Raises:
        KernelError: 常见错误码——`product_restore_mode_invalid`、
            `product_restore_confirmation_invalid`、`product_restore_not_pending`（没有未决
            恢复，也没有该请求的结果）、`product_restore_rollback_pending`、
            `product_restore_journal_invalid`、`product_restore_state_changed`、
            `product_state_busy`；未归类的IO或校验失败是`product_restore_invalid`。
    """
    _require_budget(budget_seconds)
    _require_ids(confirm_restore_id)
    if type(mode) is not str or mode not in {"complete", "rollback"}:
        raise KernelError("product_restore_mode_invalid", "恢复结算模式必须是complete或rollback")
    with _restore_errors(), product_state_owner(state_root) as owner:
        return await run_maintenance_io(
            lambda control: _controlled(
                lambda: _recover(
                    owner, confirm_restore_id, mode, control, fault or (lambda _: None)
                ),
                control,
            ),
            budget_seconds=budget_seconds,
        )
