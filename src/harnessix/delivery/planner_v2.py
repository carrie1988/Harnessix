"""Workspace事务的规划入口：在私有CAS中规划完整父目录历史，不把派生父项计为显式叶。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from uuid import UUID, uuid4

from harnessix.delivery.contracts import workspace_transaction_plan_fingerprint
from harnessix.delivery.path_case import reject_path_conflicts
from harnessix.delivery.planner import (
    DesiredWorkspaceFile,
    PreparedWorkspaceTransaction,
    _native_platform,
    _normalized_targets,
    _prepare_mutations,
)
from harnessix.delivery.preserved_mode_contracts import (
    WorkspaceMutationV2,
    WorkspaceTransactionPlanV4,
)
from harnessix.delivery.workspace_v2_contracts import WorkspaceTransactionPlanV2
from harnessix.domain.errors import KernelError
from harnessix.workspace.contracts import PlatformKind, WorkspaceResourceRequest
from harnessix.workspace.snapshot_v2 import (
    capture_workspace_snapshot_v2,
    verify_workspace_snapshot_v2,
)


def prepare_workspace_transaction_v2(
    root: str | Path,
    desired: Mapping[str, DesiredWorkspaceFile],
    *,
    request_id: str,
    checkpoint: Callable[[], None],
    write_blob: Callable[[str, bytes], None],
    read_blob: Callable[[str], bytes],
    transaction_id: UUID | None = None,
    now: datetime | None = None,
    platform: PlatformKind | None = None,
) -> PreparedWorkspaceTransaction:
    """规划一笔带完整父目录历史的事务（Snapshot v2代际）；不保存业务事务或批准。

    路径检查与前后像计算见`planner.py`。快照只列目标文件，各级父目录的观察编码为父目录历史并经
    `write_blob`存入CAS。除这些历史Blob之外不写任何东西，工作区只读。

    流程：
    1. 校验参数：时间带时区、`request_id`为1～128个字符、目标非空。
    2. 规范化路径并拒绝根、重复、保护路径与同批冲突。
    3. 捕获目标快照，父目录历史写入CAS（`capture_workspace_snapshot_v2`）。
    4. 逐个目标读出前像、算出后像（`_prepare_mutations`），第一个失败即停止。
    5. 再核对一次快照未变。
    6. 组装Plan v2或v4并计算指纹。
    任何一步失败都不保存事务、不写工作区；第3步已写入CAS的历史Blob保留，没有记录引用它们。

    Args:
        root: Workspace根目录。
        desired: 目标状态，键是相对根的路径；内容为None表示删除该文件。
        request_id: 调用方的幂等键。
        checkpoint: 规划期间反复调用的取消与期限检查。
        write_blob: 把父目录历史Blob耐久写入CAS。
        read_blob: 从CAS按摘要回读。
        transaction_id: 事务ID，缺省随机生成。
        now: 计划的创建时间，须带时区。
        platform: 路径语义所属的平台，缺省为本机平台。

    Returns:
        计划（Plan v2，或涉及0644/0755以外权限时的Plan v4）与前后像Blob；父目录历史Blob
        已经写入CAS，前后像Blob仍只在内存里，交给Store保存后才可恢复。

    Raises:
        KernelError: `delivery_plan_invalid`参数无效；
            `delivery_path_denied`路径是根、重复或受保护，或目标是目录；
            `delivery_path_case_conflict`同批路径互相冲突，或与磁盘上的名称只差大小写；
            `delivery_metadata_unsupported`现有文件带特殊权限位，或在Windows上要求可执行权限；
            `delivery_source_changed`规划期间文件发生变化；
            `delivery_plan_limit`文件超过大小上限；`delivery_no_change`某一项不产生变化；
            `workspace_platform_unsupported`平台与宿主不符；
            `workspace_closure_corrupt`父目录历史写入后回读不一致。
            快照捕获与核对自身的错误、检查点抛出的异常原样传出。
        ReadToolError: 读取现有文件时路径被拒绝或类型不符（`path_denied`、`wrong_file_type`）。
    """
    # 第1步：参数。
    checkpoint()
    selected = platform or _native_platform()
    checked_now = now or datetime.now(UTC)
    if checked_now.tzinfo is None or not 1 <= len(request_id) <= 128 or not desired:
        raise KernelError("delivery_plan_invalid", "Workspace事务规划参数无效")
    # 第2步：路径。
    normalized = _normalized_targets(desired, selected)
    # 大小写不敏感的文件系统上同一文件的不同写法（ADR 0068第2版）、同批既是文件又是父目录的路径
    # （ADR 0137），都在规划前整批拒绝。
    reject_path_conflicts(root, normalized, selected)
    # 第3步：快照与父目录历史。
    checkpoint()
    snapshot = capture_workspace_snapshot_v2(
        root,
        resources=tuple(WorkspaceResourceRequest(path=path, access="write") for path in normalized),
        platform=selected,
        checkpoint=checkpoint,
        write_blob=write_blob,
        read_blob=read_blob,
        patch_targets=True,
    )
    observations = {
        (item.path, item.access): item
        for item in snapshot.resources
        if item.location == "workspace"
    }
    # 第4步：前像与后像。
    mutations, blobs = _prepare_mutations(
        Path(root), normalized, observations, selected, checkpoint=checkpoint
    )
    # 第5步：规划结束前快照必须仍然成立。
    verify_workspace_snapshot_v2(
        snapshot, root, checkpoint=checkpoint, read_blob=read_blob, patch_targets=True
    )
    # 第6步：涉及0644/0755以外的权限时才用保留权限代际v4（ADR 0068第2版），否则仍是v2。
    plan_type: type[WorkspaceTransactionPlanV2] = (
        WorkspaceTransactionPlanV4
        if type(mutations[0]) is WorkspaceMutationV2
        else WorkspaceTransactionPlanV2
    )
    candidate = plan_type.model_construct(
        transaction_id=transaction_id or uuid4(),
        request_id=request_id,
        source=snapshot,
        mutations=mutations,
        created_at=checked_now,
        fingerprint="0" * 64,
    )
    # 仅用构造对象计算新代际摘要；对外结果必须再次经过完整领域校验。
    plan = plan_type(
        **candidate.model_dump(exclude={"fingerprint"}, warnings="error"),
        fingerprint=workspace_transaction_plan_fingerprint(candidate),
    )
    checkpoint()
    return PreparedWorkspaceTransaction(plan=plan, blobs=MappingProxyType(blobs))
