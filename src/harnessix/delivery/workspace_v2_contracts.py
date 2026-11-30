"""独立 Workspace 事务 v2；复用原完整校验、指纹与状态字段。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import TypeAdapter

from harnessix.delivery.contracts import (
    TransactionState,
    WorkspaceTransactionPlan,
    WorkspaceTransactionRecord,
)
from harnessix.execution.contracts import canonical_digest
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2


class WorkspaceTransactionPlanV2(WorkspaceTransactionPlan):
    """新指纹绑定实际 Snapshot v2 和完整父引用，旧 Plan Schema 不扩张。"""

    # 计划代际v2；指纹覆盖这个版本串，与v1计划不会相同。
    spec_version: Literal["harnessix.workspace-transaction-plan/v2"] = (
        "harnessix.workspace-transaction-plan/v2"  # type: ignore[assignment]
    )
    # 带完整父目录历史引用的来源快照（第2代快照）。
    source: WorkspaceSnapshotV2  # type: ignore[assignment]


class WorkspaceTransactionRecordV2(WorkspaceTransactionRecord):
    """全部状态不变量沿用原 Record；序列化始终采用新实际领域类型。"""

    # 记录代际v2。
    spec_version: Literal["harnessix.workspace-transaction-record/v2"] = (
        "harnessix.workspace-transaction-record/v2"  # type: ignore[assignment]
    )
    # 只能是v2计划。
    plan: WorkspaceTransactionPlanV2


def _validated_record(payload: dict[str, object]) -> WorkspaceTransactionRecordV2:
    """为除摘要外的全部字段计算`record_digest`，再完整校验为v2记录。

    Args:
        payload: 除`record_digest`外的全部记录字段；本函数会把`record_digest`写进这个字典。

    Returns:
        严格校验后的v2记录。

    Raises:
        pydantic.ValidationError: 字段组合不合记录合同（如状态与游标、时间不符）。
    """
    # 字典先计算真实 JSON 摘要，再执行完整模型校验；不构造未校验中间 Record。
    wire = TypeAdapter(dict[str, object]).dump_python(payload, mode="json", warnings="error")
    payload["record_digest"] = canonical_digest(wire)
    return WorkspaceTransactionRecordV2.model_validate(payload, strict=True)


def new_transaction_record_v2(plan: WorkspaceTransactionPlanV2) -> WorkspaceTransactionRecordV2:
    """创建完整校验的 prepared 记录，不使用旧类型序列化新父引用。

    Args:
        plan: v2事务计划。

    Returns:
        序号0、游标0、没有开始与结束时间的`prepared`记录。
    """
    return _validated_record(
        dict(
            spec_version="harnessix.workspace-transaction-record/v2",
            transaction_id=plan.transaction_id,
            plan=plan,
            state="prepared",
            sequence=0,
            cursor=0,
            started_at=None,
            finished_at=None,
            error_code=None,
        )
    )


def transition_transaction_record_v2(
    record: WorkspaceTransactionRecordV2,
    *,
    state: TransactionState,
    cursor: int,
    now: datetime,
    error_code: str | None = None,
) -> WorkspaceTransactionRecordV2:
    """沿用原状态字段计算；原 Store 状态机仍负责迁移和并发准入。

    规则与`transition_transaction_record`相同：序号加一；首次离开`prepared`时记下开始时间；
    进入`published`、`diverged`或`unknown`时记下结束时间。

    Args:
        record: 当前v2记录。
        state: 新状态。
        cursor: 新的已确认成员数。
        now: 本次迁移的时间，带时区。
        error_code: 进入`diverged`或`unknown`的原因码；其他迁移为`None`。

    Returns:
        新的v2记录（尚未保存）。

    Raises:
        pydantic.ValidationError: 新记录的状态字段组合不合法。
    """
    return _validated_record(
        dict(
            spec_version="harnessix.workspace-transaction-record/v2",
            transaction_id=record.transaction_id,
            plan=record.plan,
            state=state,
            sequence=record.sequence + 1,
            cursor=cursor,
            started_at=record.started_at or now,
            finished_at=now if state in {"published", "diverged", "unknown"} else None,
            error_code=error_code,
        )
    )
