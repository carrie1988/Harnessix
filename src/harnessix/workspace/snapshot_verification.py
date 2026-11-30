"""严格按实际快照代际复核；新历史缺少宿主端口时不得降级。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.tools.workspace import ReadOperation
from harnessix.workspace.contracts import ResourceAccess, WorkspaceSnapshot
from harnessix.workspace.snapshot import verify_workspace_snapshot
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2
from harnessix.workspace.snapshot_ports import WorkspaceSnapshotPorts
from harnessix.workspace.snapshot_v2 import verify_workspace_snapshot_v2


def verify_host_workspace_snapshot(
    expected: WorkspaceSnapshot | WorkspaceSnapshotV2,
    workspace_root: Callable[[str], Path],
    ports: WorkspaceSnapshotPorts | None,
    *,
    external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None = None,
    patch_targets: bool = False,
) -> None:
    """按快照的实际代际复核Workspace：第1代走`verify_workspace_snapshot`，
    第2代走`verify_workspace_snapshot_v2`；第2代缺少端口时不降级。

    第2代复核共用一个新建的`ReadOperation`作为检查点，整个复核受同一个默认读取时限
    （`READ_TIMEOUT_SECONDS`，5 秒）约束；端口只用于读取，不写入或修复历史。patch_targets随Action
    定义（补丁与回滚为True，ADR 0172），与规划时的捕获一致。

    Args:
        expected: 规划时捕获的快照，第1代或第2代。
        workspace_root: 按Workspace标识给出其根目录的解析函数。
        ports: 第2代快照读取父目录历史所需的端口；第1代不使用。
        external_roots: 外部根配置，须与规划时一致。
        patch_targets: 须与规划时一致。

    Raises:
        KernelError: `workspace_closure_unavailable`——快照是第2代而没有提供端口；
            `execution_plan_stale`——Workspace自规划以来有变化；`workspace_timeout`等读取错误。
    """
    root = workspace_root(expected.workspace_id)
    # 第2代：必须有CAS端口读取父目录历史。
    if isinstance(expected, WorkspaceSnapshotV2):
        if ports is None:
            raise KernelError("workspace_closure_unavailable", "完整Workspace历史端口不可用")
        # `external_roots`为`None`时不传该参数，保持原调用形状。
        if external_roots is None:
            verify_workspace_snapshot_v2(
                expected,
                root,
                checkpoint=ReadOperation().checkpoint,
                read_blob=ports.read_blob,
                patch_targets=patch_targets,
            )
        else:
            verify_workspace_snapshot_v2(
                expected,
                root,
                checkpoint=ReadOperation().checkpoint,
                read_blob=ports.read_blob,
                external_roots=external_roots,
                patch_targets=patch_targets,
            )
    else:
        # 第1代：只重新捕获并比较，不需要CAS端口。
        if external_roots is None:
            verify_workspace_snapshot(expected, root, patch_targets=patch_targets)
        else:
            verify_workspace_snapshot(
                expected, root, external_roots=external_roots, patch_targets=patch_targets
            )
