"""保留现有文件权限的Workspace事务代际（ADR 0068第2版）。

原合同用Git能表示的两种权限（0644/0755）记录文件版本，但磁盘上的真实权限还包括0664、0777等，
因此修改这类已有文件时只能拒绝。本代际记录任意普通权限位（0～0777，特殊位仍拒绝），
只在一笔事务涉及0644/0755以外的权限时使用；其余事务仍生成原代际，字节与摘要不变。
两条Snapshot路线各有一个新Plan版本：v3承接原Snapshot（v1），v4承接Snapshot v2（v2）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, ClassVar, Literal

from pydantic import Field, TypeAdapter

from harnessix.delivery.contracts import (
    MAX_TRANSACTION_FILES,
    TransactionState,
    WorkspaceDiffDocument,
    WorkspaceDiffEntry,
    WorkspaceFileVersion,
    WorkspaceMutation,
    WorkspaceTransactionPlan,
    WorkspaceTransactionRecord,
)
from harnessix.delivery.workspace_record_contracts import WorkspaceStoredRecord
from harnessix.delivery.workspace_v2_contracts import (
    WorkspaceTransactionPlanV2,
    WorkspaceTransactionRecordV2,
)
from harnessix.execution.contracts import canonical_digest

# 普通权限位；setuid、setgid、sticky位在观察文件时拒绝，不进入合同。
PermissionMode = Annotated[int, Field(ge=0, le=0o777)]
# 原代际合同能表示的两种权限；一笔事务只涉及它们时不使用本代际。
GIT_REPRESENTABLE_MODES = frozenset({0o644, 0o755})


class WorkspaceFileVersionV2(WorkspaceFileVersion):
    """文件版本的完整性规则沿用原合同，只把权限放宽为真实的普通权限位。"""

    # 真实普通权限位（0～0o777）；不存在的文件为`None`。
    mode: PermissionMode | None = None  # type: ignore[assignment]


# 保留权限代际的文件修改：前后像是WorkspaceFileVersionV2，权限可以是任意普通权限位；
# 其余字段与校验同WorkspaceMutation。
class WorkspaceMutationV2(WorkspaceMutation):
    # 本代际的成员前后像必须恰好是`WorkspaceFileVersionV2`。
    version_type: ClassVar[type[WorkspaceFileVersion]] = WorkspaceFileVersionV2
    # 前像，可带任意普通权限位。
    before: WorkspaceFileVersionV2
    # 后像，可带任意普通权限位。
    after: WorkspaceFileVersionV2


class WorkspaceTransactionPlanV3(WorkspaceTransactionPlan):
    """原Snapshot来源的保留权限计划；路径、容量与指纹规则沿用v1。"""

    # 本代际允许的成员类型。
    mutation_type: ClassVar[type[WorkspaceMutation]] = WorkspaceMutationV2
    # 计划代际v3。
    spec_version: Literal["harnessix.workspace-transaction-plan/v3"] = (
        "harnessix.workspace-transaction-plan/v3"  # type: ignore[assignment]
    )
    # 保留权限代际的成员，1～256个，排序与唯一性规则同v1。
    mutations: tuple[WorkspaceMutationV2, ...] = Field(
        min_length=1, max_length=MAX_TRANSACTION_FILES
    )


class WorkspaceTransactionPlanV4(WorkspaceTransactionPlanV2):
    """Snapshot v2来源的保留权限计划；父引用与完整父历史规则沿用v2。"""

    # 本代际允许的成员类型。
    mutation_type: ClassVar[type[WorkspaceMutation]] = WorkspaceMutationV2
    # 计划代际v4。
    spec_version: Literal["harnessix.workspace-transaction-plan/v4"] = (
        "harnessix.workspace-transaction-plan/v4"  # type: ignore[assignment]
    )
    # 保留权限代际的成员，1～256个。
    mutations: tuple[WorkspaceMutationV2, ...] = Field(
        min_length=1, max_length=MAX_TRANSACTION_FILES
    )


# 计划为WorkspaceTransactionPlanV3的事务记录；状态字段与校验沿用原记录。
class WorkspaceTransactionRecordV3(WorkspaceTransactionRecord):
    # 记录代际v3。
    spec_version: Literal["harnessix.workspace-transaction-record/v3"] = (
        "harnessix.workspace-transaction-record/v3"  # type: ignore[assignment]
    )
    # 只能是v3计划。
    plan: WorkspaceTransactionPlanV3


# 计划为WorkspaceTransactionPlanV4的事务记录；状态字段与校验沿用v2记录。
class WorkspaceTransactionRecordV4(WorkspaceTransactionRecordV2):
    # 记录代际v4。
    spec_version: Literal["harnessix.workspace-transaction-record/v4"] = (
        "harnessix.workspace-transaction-record/v4"  # type: ignore[assignment]
    )
    # 只能是v4计划。
    plan: WorkspaceTransactionPlanV4


class WorkspaceStoredRecordV4(WorkspaceStoredRecord):
    """保留权限代际的物理壳；旧程序不认识该版本，读取时失败关闭。"""

    # 物理壳版本v4。
    spec_version: Literal["harnessix.workspace-stored-record/v4"] = (
        "harnessix.workspace-stored-record/v4"  # type: ignore[assignment]
    )
    # 壳里装的领域记录版本：v3或v4，必填（没有默认值），编码时取自领域记录。
    domain_spec_version: Literal[  # type: ignore[assignment]
        "harnessix.workspace-transaction-record/v3",
        "harnessix.workspace-transaction-record/v4",
    ]


# 保留权限代际的Diff条目：前后版本可带任意普通权限位；其余同WorkspaceDiffEntry。
class WorkspaceDiffEntryV2(WorkspaceDiffEntry):
    # 变化前的版本，可带任意普通权限位。
    before: WorkspaceFileVersionV2
    # 变化后的版本，可带任意普通权限位。
    after: WorkspaceFileVersionV2


# 保留权限代际事务的审阅Diff文档：条目是WorkspaceDiffEntryV2；其余同WorkspaceDiffDocument。
class WorkspaceDiffDocumentV2(WorkspaceDiffDocument):
    # Diff文档版本v2。
    spec_version: Literal["harnessix.workspace-diff/v2"] = "harnessix.workspace-diff/v2"  # type: ignore[assignment]
    # 保留权限代际的条目，1～256条。
    entries: tuple[WorkspaceDiffEntryV2, ...] = Field(
        min_length=1, max_length=MAX_TRANSACTION_FILES
    )


# 保留权限代际的计划：v3（原Snapshot来源）或v4（Snapshot v2来源）。
PreservedModePlan = WorkspaceTransactionPlanV3 | WorkspaceTransactionPlanV4
# 保留权限代际的记录：v3或v4，与计划代际一一对应。
PreservedModeRecord = WorkspaceTransactionRecordV3 | WorkspaceTransactionRecordV4


def preserves_file_modes(plan: WorkspaceTransactionPlan) -> bool:
    """该计划是否属于保留权限代际（可能含0644/0755以外的权限）。

    Args:
        plan: 任一代际的事务计划。

    Returns:
        是v3或v4计划（含子类）时为`True`。
    """
    return isinstance(plan, WorkspaceTransactionPlanV3 | WorkspaceTransactionPlanV4)


def needs_preserved_modes(modes: list[int | None]) -> bool:
    """事务涉及的所有文件权限都能用原合同表示时返回False，原代际字节保持不变。

    Args:
        modes: 事务全部成员前后像的权限；`None`表示该侧文件不存在。

    Returns:
        任一权限不是0644或0755时为`True`。
    """
    return any(mode is not None and mode not in GIT_REPRESENTABLE_MODES for mode in modes)


def _record_type(plan: WorkspaceTransactionPlan) -> type[PreservedModeRecord]:
    """按计划的精确类型选择记录类型；不是保留权限代际的计划时抛出ValueError。

    Args:
        plan: 事务计划。

    Returns:
        v3计划对应`WorkspaceTransactionRecordV3`，v4计划对应`WorkspaceTransactionRecordV4`。

    Raises:
        ValueError: 计划的类型既不恰好是v3也不恰好是v4。
    """
    if type(plan) is WorkspaceTransactionPlanV3:
        return WorkspaceTransactionRecordV3
    if type(plan) is WorkspaceTransactionPlanV4:
        return WorkspaceTransactionRecordV4
    raise ValueError("不是保留权限代际的Workspace计划")


def _validated_record(
    record_type: type[PreservedModeRecord], payload: dict[str, object]
) -> PreservedModeRecord:
    """补上版本与`record_digest`后完整校验为保留权限代际的记录。

    Args:
        record_type: 目标记录类型（v3或v4）。
        payload: 除版本与摘要外的全部记录字段；本函数会把这两项写进这个字典。

    Returns:
        严格校验后的记录。

    Raises:
        pydantic.ValidationError: 字段组合不合记录合同。
    """
    # 与v2相同：字典先计算真实JSON摘要，再执行完整模型校验；不构造未校验中间记录。
    payload["spec_version"] = record_type.model_fields["spec_version"].default
    wire = TypeAdapter(dict[str, object]).dump_python(payload, mode="json", warnings="error")
    payload["record_digest"] = canonical_digest(wire)
    return record_type.model_validate(payload, strict=True)


def new_preserved_mode_record(plan: PreservedModePlan) -> PreservedModeRecord:
    """为保留权限代际的计划构造初始的`prepared`记录；记录类型随计划类型（V3或V4）。

    Args:
        plan: v3或v4计划。

    Returns:
        序号0、游标0、没有开始与结束时间的`prepared`记录。
    """
    return _validated_record(
        _record_type(plan),
        dict(
            transaction_id=plan.transaction_id,
            plan=plan,
            state="prepared",
            sequence=0,
            cursor=0,
            started_at=None,
            finished_at=None,
            error_code=None,
        ),
    )


def transition_preserved_mode_record(
    record: PreservedModeRecord,
    *,
    state: TransactionState,
    cursor: int,
    now: datetime,
    error_code: str | None = None,
) -> PreservedModeRecord:
    """状态字段的计算与原记录相同；原Store状态机仍负责迁移与并发准入。

    Args:
        record: 当前记录（v3或v4）。
        state: 新状态。
        cursor: 新的已确认成员数。
        now: 本次迁移的时间，带时区。
        error_code: 进入`diverged`或`unknown`的原因码；其他迁移为`None`。

    Returns:
        同代际的新记录：序号加一，首次离开`prepared`时记下开始时间，进入终态时记下结束时间。

    Raises:
        pydantic.ValidationError: 新记录的状态字段组合不合法。
    """
    return _validated_record(
        _record_type(record.plan),
        dict(
            transaction_id=record.transaction_id,
            plan=record.plan,
            state=state,
            sequence=record.sequence + 1,
            cursor=cursor,
            started_at=record.started_at or now,
            finished_at=now if state in {"published", "diverged", "unknown"} else None,
            error_code=error_code,
        ),
    )
