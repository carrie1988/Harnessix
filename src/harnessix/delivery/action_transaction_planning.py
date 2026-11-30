"""产品Patch与逆向事务共用实际来源代际的规划分派，不推导执行批准。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from harnessix.delivery.planner import DesiredWorkspaceFile, PreparedWorkspaceTransaction
from harnessix.delivery.planner_v2 import prepare_workspace_transaction_v2
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.domain.errors import KernelError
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
    Route冻结的必须是带父目录历史的快照（两者的解析只在规划上下文带父目录历史端口时成功，见
    `trusted_action.require_parent_history`）：经`prepare_workspace_transaction_v2`规划，受
    `checkpoint`与`ACTION_PLANNING_READ_TIMEOUT_SECONDS`约束，并把父目录历史写入`transactions`的
    CAS；不保存事务。

    Args:
        route: Router冻结的计划；提供计划ID（作事务ID）、来源快照与平台。
        root: Workspace根目录。
        desired: 以规范路径为键的目标内容与权限。
        transactions: 事务账本；规划器经它写入和读取Blob。
        checkpoint: 调用方的取消与期限检查；`None`时只检查规划读取期限。

    Returns:
        规划好的事务（尚未保存为记录），创建时间取当前UTC时间。

    Raises:
        KernelError: `delivery_plan_invalid`，Route冻结的是第1代快照（没有父目录历史；补丁与回滚
            的规划不会冻结这种快照，这里是防御性复核，ADR 0200）；其余见
            `prepare_workspace_transaction_v2`。
        ReadToolError: `timeout`，规划超过`ACTION_PLANNING_READ_TIMEOUT_SECONDS`。
    """
    # 只有带父目录历史的快照能规划事务；第1代快照在读取工作区之前拒绝。
    source = route.execution.workspace
    if not isinstance(source, WorkspaceSnapshotV2):
        raise KernelError("delivery_plan_invalid", "Workspace事务的Route缺少父目录历史快照")
    # 整个规划共用一个读取期限，从这里开始计时。
    operation = ReadOperation(timeout_seconds=ACTION_PLANNING_READ_TIMEOUT_SECONDS)

    def check() -> None:
        """先执行调用方的检查，再检查规划读取期限；任一方抛出的异常原样传出。"""
        if checkpoint is not None:
            checkpoint()
        operation.checkpoint()

    return prepare_workspace_transaction_v2(
        root,
        desired,
        request_id=f"action:{route.execution.plan_id}",
        transaction_id=route.execution.plan_id,
        platform=source.platform,
        checkpoint=check,
        write_blob=transactions.put_blob,
        read_blob=transactions.blob,
    )
