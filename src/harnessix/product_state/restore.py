"""用一份备份整体替换状态目录。

先在旁边准备好副本并记录意图，再改名替换；原来的目录改名保留。中断后由用户决定继续或回退，
在此之前产品拒绝启动。
"""

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime

from harnessix.domain.errors import KernelError
from harnessix.domain.models import ContractModel, utc_now
from harnessix.host.postgres import workspace_postgres
from harnessix.product_config.private_json import write_private_json
from harnessix.product_state.backup import STATE, Deadline, copy_state, verify_backup
from harnessix.product_state.owner import owner_lock_path, pending_restore_path, state_lock

type Direction = Literal["complete", "rollback"]


# 一次恢复的意图，在改动状态目录之前写入。
class RestorePlan(ContractModel):
    # 本次恢复的编号，临时目录以它命名。
    restore_id: UUID
    # 使用哪一份备份。
    backup_id: UUID
    # 恢复之前是否有状态目录。
    had_state: bool
    # 中断后应当继续完成，还是退回原来的状态。
    direction: Direction = "complete"


# 一次恢复的结果。
class RestoreResult(ContractModel):
    # 本次恢复的编号。
    restore_id: UUID
    # 使用的备份。
    backup_id: UUID
    # 已经恢复，或已经退回原来的状态。
    status: Literal["restored", "rolled_back"]
    # 原来的状态目录是否改名保留。
    retained_previous_state: bool
    # 完成的时间。
    completed_at: AwareDatetime


@dataclass(frozen=True, slots=True)
class _Places:
    """一次恢复用到的各个位置，全部在状态目录的同一个上级目录中，因此可以直接改名。"""

    # 状态目录。
    root: Path
    # 本次恢复的编号。
    restore_id: UUID

    @property
    def candidate(self) -> Path:
        """准备好的副本。"""
        return self.root.parent / f".harnessix-restore-{self.restore_id}.candidate"

    @property
    def previous(self) -> Path:
        """原来的状态目录。"""
        return self.root.parent / f".harnessix-restore-{self.restore_id}.previous"

    @property
    def result(self) -> Path:
        """结果的记录。"""
        return owner_lock_path(self.root).parent / f"restore-{self.restore_id}.json"

    def recorded(self) -> RestoreResult | None:
        """读取这次恢复已有的结果。

        Returns:
            结果；还没有完成时为 None。
        """
        if not self.result.is_file():
            return None
        return RestoreResult.model_validate_json(self.result.read_bytes())


def restore_state(
    state: Path, backup: Path, *, restore_id: UUID, confirmed: UUID, deadline: Deadline
) -> RestoreResult:
    """用备份替换状态目录。同一编号重复请求时只返回原来的结果，不会再次替换。

    Args:
        state: 状态目录，不能正在使用，可以不存在。
        backup: 备份目录。
        restore_id: 这次恢复的编号，由用户指定并保存。
        confirmed: 用户确认要使用的备份编号。
        deadline: 准备副本的时限；开始替换后不再中断。

    Returns:
        结果。

    Raises:
        KernelError: 正在使用，备份不可信，编号不一致，或有另一次恢复没有完成。
        OSError: 不能读写文件。
    """
    with state_lock(state) as root:
        places = _Places(root, restore_id)
        if pending_restore_path(root).exists():
            raise KernelError(
                "product_state_restore_pending", "有一次恢复没有完成，请先用 recover 继续或回退"
            )
        done = places.recorded()
        if done is not None:
            if done.backup_id != confirmed:
                raise KernelError("product_restore_id_conflict", "这个恢复编号已用于另一份备份")
            return done
        manifest = verify_backup(root, backup, deadline)
        if manifest.backup_id != confirmed:
            raise KernelError("product_restore_confirmation_mismatch", "确认的编号与备份不一致")
        # 上一次准备到一半时留下的副本。
        shutil.rmtree(places.candidate, ignore_errors=True)
        copy_state(backup / STATE, places.candidate, deadline)
        had_state = root.exists()
        workspace_postgres(root).stop()
        plan = RestorePlan(restore_id=restore_id, backup_id=manifest.backup_id, had_state=had_state)
        write_private_json(pending_restore_path(root), plan.model_dump(mode="json"))
        return _settle(places, plan)


def recover_restore(state: Path, *, confirmed: UUID, direction: Direction) -> RestoreResult:
    """继续或回退一次中断的恢复。

    Args:
        state: 状态目录。
        confirmed: 用户确认的恢复编号。
        direction: 继续，或回到恢复之前。

    Returns:
        结果。

    Raises:
        KernelError: 正在使用，没有这次未完成的恢复，或已经选择回退却要求继续。
        OSError: 不能读写文件。
    """
    with state_lock(state) as root:
        places, pending = _Places(root, confirmed), pending_restore_path(root)
        if not pending.is_file():
            done = places.recorded()
            if done is None:
                raise KernelError("product_restore_not_pending", "没有这个编号的恢复")
            return done
        plan = RestorePlan.model_validate_json(pending.read_bytes())
        if plan.restore_id != confirmed:
            raise KernelError("product_restore_confirmation_mismatch", "未完成的是另一次恢复")
        if plan.direction == "rollback" and direction == "complete":
            raise KernelError("product_restore_rollback_pending", "已经开始回退，不能改为继续")
        plan = plan.model_copy(update={"direction": direction})
        write_private_json(pending, plan.model_dump(mode="json"))
        return _settle(places, plan)


def _settle(places: _Places, plan: RestorePlan) -> RestoreResult:
    """按意图替换或回退目录，然后记录结果。每一步中断后都可以重新执行。

    Args:
        places: 各个位置。
        plan: 意图。

    Returns:
        结果。

    Raises:
        KernelError: 目录与意图不符，可能被其他程序改动过。
        OSError: 不能改名或删除。
    """
    if places.recorded() is None:
        if plan.direction == "complete":
            _replace(places)
        else:
            _put_back(places, plan)
        if places.root.exists() != (plan.direction == "complete" or plan.had_state):
            raise KernelError("product_restore_state_changed", "状态目录与恢复的记录不一致")
        result = RestoreResult(
            restore_id=plan.restore_id,
            backup_id=plan.backup_id,
            status="restored" if plan.direction == "complete" else "rolled_back",
            retained_previous_state=places.previous.exists(),
            completed_at=utc_now(),
        )
        write_private_json(places.result, result.model_dump(mode="json"))
    pending_restore_path(places.root).unlink()
    done = places.recorded()
    assert done is not None
    return done


def _replace(places: _Places) -> None:
    """把原来的目录改名保留，再把副本改名为状态目录。

    Args:
        places: 各个位置。
    """
    if not places.candidate.exists():
        return
    if places.root.exists():
        os.rename(places.root, places.previous)
    os.rename(places.candidate, places.root)


def _put_back(places: _Places, plan: RestorePlan) -> None:
    """把原来的目录改回原名，并删除副本。

    Args:
        places: 各个位置。
        plan: 意图。
    """
    replaced = places.previous.exists() or not plan.had_state
    if replaced and places.root.exists():
        os.rename(places.root, places.candidate)
    if places.previous.exists():
        os.rename(places.previous, places.root)
    if places.candidate.exists():
        shutil.rmtree(places.candidate)
