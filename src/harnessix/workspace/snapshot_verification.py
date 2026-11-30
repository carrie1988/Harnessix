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
    """一次复核共用原读取期限；端口只读验证，不捕获写入或修复历史。

    patch_targets随Action定义（补丁与回滚为True，ADR 0172），与规划时的捕获一致。

    Args:
        expected: 规划时捕获的快照，第1代或第2代。
        workspace_root: 按Workspace标识给出其根目录的解析函数。
        ports: 第2代快照读取父目录历史所需的端口；第1代不使用。
        external_roots: 外部根配置，须与规划时一致。

    Raises:
        KernelError: `workspace_closure_unavailable`——快照是第2代而没有提供端口；
            `execution_plan_stale`——Workspace自规划以来有变化。
    """
    root = workspace_root(expected.workspace_id)
    if isinstance(expected, WorkspaceSnapshotV2):
        if ports is None:
            raise KernelError("workspace_closure_unavailable", "完整Workspace历史端口不可用")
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
        if external_roots is None:
            verify_workspace_snapshot(expected, root, patch_targets=patch_targets)
        else:
            verify_workspace_snapshot(
                expected, root, external_roots=external_roots, patch_targets=patch_targets
            )
