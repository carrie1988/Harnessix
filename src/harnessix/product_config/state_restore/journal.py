"""原地址根外恢复Journal：不可覆盖发布、原计划Hash及粘性回退决定，不修改用户状态库。"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from uuid import UUID, uuid4

from harnessix.domain.errors import KernelError
from harnessix.product_config.state_backup.files import (
    PrivateStateTree,
    publish_tree,
    read_small,
    write_new,
)
from harnessix.product_config.state_backup.operations import trusted_backup_manifest
from harnessix.product_config.state_owner.owner import ProductStateOwner, state_owner_anchor
from harnessix.product_config.state_restore.contracts import (
    ACTIVE_RESTORE_FILE,
    MAX_RESTORE_RECORD_BYTES,
    ProductStateRestorePlan,
    ProductStateRestorePointer,
    ProductStateRestoreResult,
    ProductStateRollbackDecision,
    journal_directory,
)


def invalid_journal() -> KernelError:
    """构造Journal不匹配的统一错误，不在公开错误中携带原记录或路径。

    Returns:
        错误码为`product_restore_journal_invalid`的`KernelError`，由调用方抛出。
    """
    return KernelError("product_restore_journal_invalid", "恢复Journal身份、原来源或记录无效")


def directory_identity(path: Path) -> tuple[int, int] | None:
    """返回目录的（设备号，inode）；目录不存在时返回None。

    缺失与已存在严格区分：路径存在（包括悬空的符号链接）时必须是当前用户的私有目录，
    否则失败；不跟随叶对象的链接，也不修复权限。

    Args:
        path: 状态目录、候选目录或保留目录的路径。

    Returns:
        （设备号，inode）；路径不存在时为None。

    Raises:
        KernelError: `product_restore_journal_invalid`，inode不大于 0；以及私有目录核对的错误
            （`product_backup_files_invalid`等）。
        OSError: 路径存在但无法作为目录打开，例如它是符号链接。
    """
    if not os.path.lexists(path):
        return None
    with PrivateStateTree(path):
        info = path.lstat()
        if info.st_ino <= 0:
            raise invalid_journal()
        return info.st_dev, info.st_ino


def write_record(anchor: PrivateStateTree, name: str, body: bytes) -> None:
    """在锚点目录里写一条Journal记录：先写入并落盘临时文件，再不可覆盖地改名为`name`。

    改名报错时不删除临时文件或目标：改名可能已经提交，只是确认丢失。

    Args:
        anchor: 打开的锚点目录树。
        name: 记录的树内相对路径，例如`restore-<id>/plan.json`或`restore-active.json`。
        body: 记录内容，1 到`MAX_RESTORE_RECORD_BYTES`字节。

    Raises:
        KernelError: `product_restore_journal_invalid`，`body`为空或超限；以及私有文件端口的错误。
        OSError: 目标已存在或改名失败。
    """
    if not 0 < len(body) <= MAX_RESTORE_RECORD_BYTES:
        raise invalid_journal()
    temporary = name.rsplit("/", 1)[0] + "/" if "/" in name else ""
    temporary += f"record-{uuid4()}.pending"
    write_new(anchor, temporary, body)
    publish_tree(anchor.path / temporary, anchor.path / name)


def activate_restore(owner: ProductStateOwner, plan: ProductStateRestorePlan) -> None:
    """写入恢复计划与活动指针，使计划生效；两者都落盘之后才允许第一次改名状态目录。

    流程：确认没有未决恢复；创建Journal子目录（已存在即失败）；写入`plan.json`；写入指向
    该计划原字节摘要的`restore-active.json`。活动指针存在期间，产品启动与新的维护操作都会被
    `product_state_restore_pending`拒绝。

    Args:
        owner: 已取得的状态目录Owner。
        plan: 已准备好的恢复计划。

    Raises:
        KernelError: `product_restore_id_conflict`，该请求ID的Journal目录已存在；
            `product_state_restore_pending`，已有未决恢复；以及写入记录的错误。
    """
    owner.require_ready(owner.state_root)
    with PrivateStateTree(state_owner_anchor(owner.state_root)) as anchor:
        directory = journal_directory(plan.restore_id)
        if os.path.lexists(anchor.path / directory):
            raise KernelError("product_restore_id_conflict", "恢复请求ID已有记录，禁止覆盖")
        anchor.directory(directory)
        body = plan.model_dump_json(warnings="error").encode()
        write_record(anchor, directory + "/plan.json", body)
        pointer = ProductStateRestorePointer(
            restore_id=plan.restore_id, plan_sha256=hashlib.sha256(body).hexdigest()
        )
        write_record(
            anchor, ACTIVE_RESTORE_FILE, pointer.model_dump_json(warnings="error").encode()
        )


def read_plan(
    owner: ProductStateOwner, restore_id: UUID, *, active: bool
) -> tuple[ProductStateRestorePlan, str]:
    """读取并核对一次恢复的计划，返回计划与它原字节的SHA-256。

    核对内容：`active`为真时活动指针指向本请求且摘要等于计划原字节的摘要；计划的请求ID、
    锚点名与父目录身份属于当前状态目录地址；内嵌的清单仍能经锚点里的备份回执确认可信。

    Args:
        owner: 已取得的状态目录Owner。
        restore_id: 恢复请求ID。
        active: 为真时要求它是当前的未决恢复。

    Returns:
        二元组：恢复计划，计划原字节的SHA-256。

    Raises:
        KernelError: `product_restore_journal_invalid`，上述任一项不符；以及读取记录与备份回执
            核对的错误。
        pydantic.ValidationError: 记录不是合法合同。
    """
    owner.require(owner.state_root)
    with PrivateStateTree(state_owner_anchor(owner.state_root)) as anchor:
        body = read_small(
            anchor, journal_directory(restore_id) + "/plan.json", MAX_RESTORE_RECORD_BYTES
        )
        digest = hashlib.sha256(body).hexdigest()
        if active:
            pointer = ProductStateRestorePointer.model_validate_json(
                read_small(anchor, ACTIVE_RESTORE_FILE, 4096)
            )
            if pointer.restore_id != restore_id or pointer.plan_sha256 != digest:
                raise invalid_journal()
        plan = ProductStateRestorePlan.model_validate_json(body)
    parent = owner.state_root.parent.stat()
    if (
        plan.restore_id != restore_id
        or plan.owner_address_key != state_owner_anchor(owner.state_root).name
        or plan.parent_identity != (parent.st_dev, parent.st_ino)
    ):
        raise invalid_journal()
    if trusted_backup_manifest(owner, plan.manifest_json.encode()) != plan.manifest:
        raise invalid_journal()
    return plan, digest


def read_result(owner: ProductStateOwner, restore_id: UUID) -> ProductStateRestoreResult | None:
    """读取一次恢复请求已落盘的结果；不存在时不创建记录，也不推断成功。

    Args:
        owner: 已取得的状态目录Owner。
        restore_id: 恢复请求ID。

    Returns:
        已落盘的结果；没有结果时为None。

    Raises:
        KernelError: `product_restore_journal_invalid`，结果里的请求ID不符。
        pydantic.ValidationError: 结果不是合法合同。
    """
    with PrivateStateTree(state_owner_anchor(owner.state_root)) as anchor:
        name = journal_directory(restore_id) + "/result.json"
        if not os.path.lexists(anchor.path / name):
            return None
        result = ProductStateRestoreResult.model_validate_json(read_small(anchor, name, 4096))
        if result.restore_id != restore_id:
            raise invalid_journal()
        return result


def rollback_requested(owner: ProductStateOwner, restore_id: UUID, digest: str) -> bool:
    """判断是否已经为这次恢复选择过回退；回退决定与计划摘要绑定，一经写入不可撤销。

    损坏的决定记录不能当作“未选择”，以免把已开始的回退改成继续恢复。

    Args:
        owner: 已取得的状态目录Owner。
        restore_id: 恢复请求ID。
        digest: 计划原字节的SHA-256。

    Returns:
        已有与本计划匹配的回退决定时为真；没有决定记录时为假。

    Raises:
        KernelError: `product_restore_journal_invalid`，决定记录的请求ID或计划摘要不符。
        pydantic.ValidationError: 决定记录不是合法合同。
    """
    with PrivateStateTree(state_owner_anchor(owner.state_root)) as anchor:
        name = journal_directory(restore_id) + "/rollback.json"
        if not os.path.lexists(anchor.path / name):
            return False
        decision = ProductStateRollbackDecision.model_validate_json(read_small(anchor, name, 4096))
        if decision.restore_id != restore_id or decision.plan_sha256 != digest:
            raise invalid_journal()
        return True


def request_rollback(owner: ProductStateOwner, restore_id: UUID, digest: str) -> None:
    """在回退第一次改名之前写入回退决定；已有决定时直接返回，重试沿用原决定。

    Args:
        owner: 已取得的状态目录Owner。
        restore_id: 恢复请求ID。
        digest: 计划原字节的SHA-256。

    Raises:
        KernelError: 已有决定记录不匹配（`product_restore_journal_invalid`），或写入失败。
    """
    if rollback_requested(owner, restore_id, digest):
        return
    with PrivateStateTree(state_owner_anchor(owner.state_root)) as anchor:
        decision = ProductStateRollbackDecision(restore_id=restore_id, plan_sha256=digest)
        write_record(
            anchor,
            journal_directory(restore_id) + "/rollback.json",
            decision.model_dump_json(warnings="error").encode(),
        )


def finish_restore(owner: ProductStateOwner, result: ProductStateRestoreResult) -> None:
    """把恢复结果不可覆盖地写入Journal；之后由调用方清除活动指针、解除启动阻断。

    Args:
        owner: 已取得的状态目录Owner。
        result: 已核对完成的恢复结果。

    Raises:
        OSError: 该请求已有结果文件，或写入失败。
        KernelError: 记录超限或私有文件端口的错误。
    """
    with PrivateStateTree(state_owner_anchor(owner.state_root)) as anchor:
        write_record(
            anchor,
            journal_directory(result.restore_id) + "/result.json",
            result.model_dump_json(warnings="error").encode(),
        )


def clear_active_restore(owner: ProductStateOwner, restore_id: UUID, digest: str) -> None:
    """删除活动指针，解除启动阻断；只能在结果已落盘之后调用。POSIX上删除后同步锚点目录。

    Args:
        owner: 已取得的状态目录Owner。
        restore_id: 恢复请求ID。
        digest: 计划原字节的SHA-256。

    Raises:
        KernelError: `product_restore_journal_invalid`，活动指针指向别的请求或别的计划字节。
        OSError: 活动指针不存在或删除失败。
    """
    with PrivateStateTree(state_owner_anchor(owner.state_root)) as anchor:
        pointer = ProductStateRestorePointer.model_validate_json(
            read_small(anchor, ACTIVE_RESTORE_FILE, 4096)
        )
        if pointer.restore_id != restore_id or pointer.plan_sha256 != digest:
            raise invalid_journal()
        (anchor.path / ACTIVE_RESTORE_FILE).unlink()
        if os.name == "posix":
            os.fsync(anchor._root_fd)
