"""恢复目录切换的可重入状态机；实际对象身份决定位置，错误响应不证明Rename未发生。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.product_config.state_backup.files import PrivateStateTree, publish_tree
from harnessix.product_config.state_backup.operations import (
    _verify_current_key,
    verify_state_snapshot,
)
from harnessix.product_config.state_owner.owner import ProductStateOwner
from harnessix.product_config.state_restore.contracts import (
    ProductStateRestorePlan,
    ProductStateRestoreResult,
    RestoreMode,
)
from harnessix.product_config.state_restore.journal import (
    clear_active_restore,
    directory_identity,
    finish_restore,
    read_result,
    request_rollback,
    rollback_requested,
)
from harnessix.product_config.state_restore.prepare import require_current_quiet, restore_paths
from harnessix.session.maintenance_io import MaintenanceIOControl


def changed_state() -> KernelError:
    """构造“目录身份或位置与计划不一致”的错误；实际对象不符时拒绝，不删除或覆盖未知目录。

    Returns:
        错误码为`product_restore_state_changed`的`KernelError`，由调用方抛出。
    """
    return KernelError("product_restore_state_changed", "恢复目录身份或位置与原计划不一致")


def _snapshot(path: Path, plan: ProductStateRestorePlan, control: MaintenanceIOControl) -> None:
    """核对`path`处的状态树与计划里的清单完全一致。

    Args:
        path: 要核对的目录（状态目录或候选目录）。
        plan: 恢复计划，提供可信清单。
        control: 期限与取消的检查点。

    Raises:
        KernelError: 核对不通过（见`verify_state_snapshot`）。
    """
    with PrivateStateTree(path) as tree:
        verify_state_snapshot(tree, plan.manifest, control)


def _complete(
    owner: ProductStateOwner,
    plan: ProductStateRestorePlan,
    control: MaintenanceIOControl,
    fault: Callable[[str], None],
) -> None:
    """把目录切换推进到终点（状态目录就是候选）；可以从任何中间位置重入。

    先看状态目录、候选、保留目录三个位置上实际是哪个对象，再决定下一步：已经切换完成则
    只验真；否则先把原状态目录改名保留，再把候选改名为状态目录。位置与计划对不上时以
    `product_restore_state_changed`拒绝，不删除也不覆盖任何未知目录。

    可能的状态与迁移（按目录身份识别）：
    1. 终点：状态目录是候选、候选位置为空、保留位置是恢复前的状态（原先没有时为空）。只核对
       状态目录与清单一致，然后返回。
    2. 起点：候选在候选位置、状态目录是恢复前的状态、保留位置为空。核对候选与清单、候选密钥
       与当前密钥一致、当前状态静止，然后把状态目录改名到保留位置，触发
       `restore.after_previous`，进入状态 3。
    3. 状态目录为空、候选在候选位置、保留位置是恢复前的状态（或为空）。把候选改名为状态目录，
       触发`restore.after_publish`，再核对新状态目录与清单一致。

    Args:
        owner: 已取得的状态目录Owner。
        plan: 已从Journal读出并核对过的恢复计划。
        control: 期限与取消的检查点。
        fault: 故障注入钩子，参数是故障点名称；仅测试使用。

    Raises:
        KernelError: `product_restore_state_changed`，位置组合不属于上述状态；以及核对、改名的错误。
    """
    candidate, previous = restore_paths(owner, plan.restore_id)
    # 按目录身份识别三个位置上现在各是哪个对象。
    root_id, copy_id, old_id = (
        directory_identity(path) for path in (owner.state_root, candidate, previous)
    )
    # 状态 1（终点）：只验真。
    if root_id == plan.candidate_identity:
        if copy_id is not None or old_id != plan.previous_identity:
            raise changed_state()
        _snapshot(owner.state_root, plan, control)
        return
    if copy_id != plan.candidate_identity:
        raise changed_state()
    _snapshot(candidate, plan, control)
    # 状态 2（起点）：核对候选与当前密钥、确认静止后，把原状态目录改名到保留位置。
    if plan.previous_identity is not None and root_id == plan.previous_identity and old_id is None:
        with PrivateStateTree(candidate) as tree:
            _verify_current_key(owner, tree)
        require_current_quiet(owner, control)
        control.checkpoint()
        publish_tree(owner.state_root, previous)
        fault("restore.after_previous")
        root_id, old_id = directory_identity(owner.state_root), directory_identity(previous)
    # 状态 3：状态目录必须已空出，保留位置必须是恢复前的状态。
    if root_id is not None or old_id != plan.previous_identity:
        raise changed_state()
    control.checkpoint()
    owner.require(owner.state_root)
    # 把候选改名为状态目录，然后核对新状态目录与清单一致。
    publish_tree(candidate, owner.state_root)
    fault("restore.after_publish")
    _snapshot(owner.state_root, plan, control)


def _rollback(
    owner: ProductStateOwner,
    plan: ProductStateRestorePlan,
    control: MaintenanceIOControl,
    fault: Callable[[str], None],
) -> None:
    """把目录切换退回起点（状态目录就是恢复前的状态）；可以从任何中间位置重入。

    已在起点则不动；候选已经成为状态目录时先把它改名回候选位置，再把保留的原状态改名
    回来。恢复前没有状态目录的，回退后状态目录同样不存在。候选目录保留，不删除。

    三个位置（状态目录、候选位置、保留位置）上的对象按目录身份识别，可能的状态与迁移：
    1. 起点：状态目录是恢复前的状态（恢复前没有状态目录时为空），保留位置为空，候选位置为空或
       是候选。直接返回。
    2. 候选在状态目录、候选位置为空、原状态在保留位置：把状态目录改名回候选位置，然后触发故障点
       `restore.rollback_after_candidate`，进入状态 3。
    3. 状态目录为空、候选在候选位置、原状态在保留位置（恢复前没有状态目录时保留位置为空）：把保留
       的原状态改名回状态目录（原来没有时不改名），然后触发故障点`restore.rollback_after_previous`，
       最后确认状态目录就是恢复前的状态。
    其他任何组合都抛出`product_restore_state_changed`，不删除、不覆盖未知目录。

    Args:
        owner: 已取得的状态目录Owner。
        plan: 已从Journal读出并核对过的恢复计划。
        control: 期限与取消的检查点。
        fault: 故障注入钩子，参数是故障点名称；仅测试使用。
    """
    candidate, previous = restore_paths(owner, plan.restore_id)
    root_id, copy_id, old_id = (
        directory_identity(path) for path in (owner.state_root, candidate, previous)
    )
    # 状态 1（起点）：什么都不做。
    if root_id == plan.previous_identity and old_id is None:
        if copy_id not in {None, plan.candidate_identity}:
            raise changed_state()
        return
    # 状态 2：候选在状态目录，先把它改名回候选位置。
    if root_id == plan.candidate_identity:
        if copy_id is not None or old_id != plan.previous_identity:
            raise changed_state()
        control.checkpoint()
        publish_tree(owner.state_root, candidate)
        fault("restore.rollback_after_candidate")
        root_id, copy_id = directory_identity(owner.state_root), directory_identity(candidate)
    if not _is_candidate_moved_out(plan, root_id, copy_id, old_id):
        raise changed_state()
    # 状态 3：把保留的原状态改名回状态目录（恢复前没有状态目录时不改名）。
    if plan.previous_identity is not None:
        control.checkpoint()
        publish_tree(previous, owner.state_root)
        fault("restore.rollback_after_previous")
    if directory_identity(owner.state_root) != plan.previous_identity:
        raise changed_state()


def _is_candidate_moved_out(
    plan: ProductStateRestorePlan,
    root_id: tuple[int, int] | None,
    copy_id: tuple[int, int] | None,
    old_id: tuple[int, int] | None,
) -> bool:
    """判断回退是否处于状态 3：状态目录为空，候选在候选位置，保留位置是恢复前的状态（或为空）。

    Args:
        plan: 恢复计划，提供候选与恢复前状态的身份。
        root_id: 状态目录当前的身份；None表示不存在。
        copy_id: 候选位置当前的身份；None表示不存在。
        old_id: 保留位置当前的身份；None表示不存在。

    Returns:
        三个位置都符合状态 3 时为真。
    """
    return (
        root_id is None and copy_id == plan.candidate_identity and old_id == plan.previous_identity
    )


def settle_restore(
    owner: ProductStateOwner,
    plan: ProductStateRestorePlan,
    digest: str,
    mode: RestoreMode,
    control: MaintenanceIOControl,
    fault: Callable[[str], None],
) -> ProductStateRestoreResult:
    """沿原计划结算命名空间；原终态先验真，回退决定先耐久，再撤销启动保护。

    Args:
        owner: 状态目录的Owner。
        plan: 从Journal读出的原计划。
        digest: 计划原字节的SHA-256，绑定活动指针与回退决定。
        mode: 继续完成或回退。
        control: 期限与取消的检查点。
        fault: 故障注入钩子，仅测试使用。

    Returns:
        本次恢复的结果；已有结果时核对当前目录仍与它相符后原样返回。

    Raises:
        KernelError: `product_restore_rollback_pending`，已经选择回退却要求继续；
            `product_restore_state_changed`，目录的身份或位置与计划不一致；
            `product_restore_journal_invalid`，Journal记录不匹配。
    """
    owner.require(owner.state_root)
    # 已有结果：只核对当前目录仍与结果相符，再清除活动指针，不重复切换。
    prior = read_result(owner, plan.restore_id)
    if prior is not None:
        _verify_finished(owner, plan, prior, control)
        clear_active_restore(owner, plan.restore_id, digest)
        return prior
    # 回退决定一经写入不可撤销：已选回退时拒绝改为继续。
    requested = rollback_requested(owner, plan.restore_id, digest)
    if requested and mode != "rollback":
        raise KernelError("product_restore_rollback_pending", "恢复已选择回退，不能改为继续恢复")
    # 回退先写决定再改名，崩溃后重入时沿用同一选择。
    if mode == "rollback":
        request_rollback(owner, plan.restore_id, digest)
        _rollback(owner, plan, control, fault)
    else:
        _complete(owner, plan, control, fault)
    # 目录已到终点：先写结果，再清除活动指针、解除启动阻断。
    result = ProductStateRestoreResult(
        restore_id=plan.restore_id,
        backup_id=plan.manifest.backup_id,
        status="rolled_back" if mode == "rollback" else "restored",
        retained_previous_state=mode == "complete" and plan.previous_identity is not None,
        completed_at=utc_now(),
    )
    finish_restore(owner, result)
    fault("restore.after_result")
    clear_active_restore(owner, plan.restore_id, digest)
    return result


def _verify_finished(
    owner: ProductStateOwner,
    plan: ProductStateRestorePlan,
    result: ProductStateRestoreResult,
    control: MaintenanceIOControl,
) -> None:
    """核对已落盘的结果仍与当前目录相符；只验真，不再执行任何切换。

    `restored`要求：状态目录是候选、候选位置为空、保留位置是恢复前的状态，`retained_previous_state`
    与是否存在恢复前状态一致，状态目录与清单一致。`rolled_back`要求：状态目录是恢复前的状态、
    保留位置为空、候选位置为空或仍是候选、`retained_previous_state`为假。

    Args:
        owner: 已取得的状态目录Owner。
        plan: 恢复计划。
        result: 已落盘的结果。
        control: 期限与取消的检查点。

    Raises:
        KernelError: `product_restore_state_changed`，结果的备份ID或当前目录与上述要求不符；
            以及核对清单的错误。
    """
    candidate, previous = restore_paths(owner, plan.restore_id)
    root_id, copy_id, old_id = (
        directory_identity(path) for path in (owner.state_root, candidate, previous)
    )
    if result.backup_id != plan.manifest.backup_id:
        raise changed_state()
    if result.status == "restored":
        if (
            root_id != plan.candidate_identity
            or copy_id is not None
            or old_id != plan.previous_identity
            or result.retained_previous_state != (plan.previous_identity is not None)
        ):
            raise changed_state()
        _snapshot(owner.state_root, plan, control)
    elif (
        root_id != plan.previous_identity
        or old_id is not None
        or copy_id not in {None, plan.candidate_identity}
        or result.retained_previous_state
    ):
        raise changed_state()
