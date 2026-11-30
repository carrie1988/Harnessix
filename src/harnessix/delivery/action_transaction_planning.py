"""产品Patch与逆向事务共用实际来源代际的规划分派，不推导执行批准。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from harnessix.delivery.planner import (
    DesiredWorkspaceFile,
    PreparedWorkspaceTransaction,
    prepare_workspace_transaction,
)
from harnessix.delivery.planner_v2 import prepare_workspace_transaction_v2
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.tools.workspace import ReadOperation
from harnessix.trusted_actions.contracts import ActionRoutePlan
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2

# 审批预览与逆向规划要观察全部目标及其父目录并写入内容Blob，耗时随补丁规模和磁盘负载增长；
# 不能沿用模型读工具的5秒上限，否则繁忙机器上的大补丁会在任何写入前被误判失败。
# 用户取消仍经checkpoint即时生效。
ACTION_PLANNING_READ_TIMEOUT_SECONDS = 30


def prepare_action_workspace_transaction(
    route: ActionRoutePlan,
    root: Path,
    desired: Mapping[str, DesiredWorkspaceFile],
    transactions: SQLiteWorkspaceTransactionStore,
    *,
    checkpoint: Callable[[], None] | None = None,
) -> PreparedWorkspaceTransaction:
    """为一条Route规划同身份的Workspace事务：事务ID取计划ID，请求ID是`action:<计划ID>`。

    两个产品动作（补丁与回滚）复用相同CAS、来源及请求身份；调用方仍须核对完整Route。
    按Route冻结的快照代际选择规划器：带父目录历史的走`prepare_workspace_transaction_v2`，受
    `checkpoint`与`ACTION_PLANNING_READ_TIMEOUT_SECONDS`约束，并把父目录历史写入`transactions`
    的CAS；否则走`prepare_workspace_transaction`。两条路径都不保存事务。
    """
    operation = ReadOperation(timeout_seconds=ACTION_PLANNING_READ_TIMEOUT_SECONDS)

    def check() -> None:
        if checkpoint is not None:
            checkpoint()
        operation.checkpoint()

    if isinstance(route.execution.workspace, WorkspaceSnapshotV2):
        return prepare_workspace_transaction_v2(
            root,
            desired,
            request_id=f"action:{route.execution.plan_id}",
            transaction_id=route.execution.plan_id,
            platform=route.execution.workspace.platform,
            checkpoint=check,
            write_blob=transactions.put_blob,
            read_blob=transactions.blob,
        )
    return prepare_workspace_transaction(
        root,
        desired,
        request_id=f"action:{route.execution.plan_id}",
        transaction_id=route.execution.plan_id,
        platform=route.execution.workspace.platform,
    )
