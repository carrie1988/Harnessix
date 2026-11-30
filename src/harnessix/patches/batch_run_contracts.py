"""运行终止原因与文件效果分离；不改变既有组审批契约。"""

from typing import Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from harnessix.patches.batch_contracts import MAX_BATCH_FILES
from harnessix.patches.managed_contracts import PatchState
from harnessix.tools.contracts import ReadContract, Revision

# 一条运行记录序列化后的字节上限。
MAX_RUN_EVENT_BYTES = 1024
# 整组运行的终止原因。
StopReason = Literal["completed", "cancelled", "timeout", "failed", "interrupted"]
# 单个成员对文件的效果。
MemberEffect = Literal["not_applied", "applied", "unknown"]
# 整组效果：partial表示只有部分成员已应用。
BatchEffect = Literal["not_applied", "applied", "partial", "unknown"]
# 视为已应用的成员状态（含恢复时观察到后像）。
APPLIED = frozenset({"applied", "observed_after"})


def member_effect(state: PatchState) -> MemberEffect:
    """由成员状态得出它对文件的效果。

    APPLIED中的状态为已应用；pending、approved、failed、observed_before为未应用；其余为未知。

    Args:
        state: 成员状态。

    Returns:
        `applied`、`not_applied`或`unknown`。
    """
    if state in APPLIED:
        return "applied"
    if state in {"pending", "approved", "failed", "observed_before"}:
        return "not_applied"
    return "unknown"


def ordered_progress(states: tuple[PatchState, ...]) -> None:
    """成员状态必须是已应用前缀、至多一个未成功成员、其后全为pending，且没有rejected。

    这一形状对应整组按顺序逐个执行、遇到第一个未成功的成员即停止。

    Args:
        states: 按成员顺序排列的状态。

    Raises:
        ValueError: 状态序列不符合这一形状。
    """
    stopped = False
    for state in states:
        if state == "rejected" or (stopped and state != "pending"):
            raise ValueError("组成员不是成功前缀、至多一个未成功成员和未开始后缀")
        if state not in APPLIED:
            stopped = True


# 一次整组运行的记录：started，或带终止原因的finished；started、completed与interrupted不能带错误码。
class BatchRunRecord(ReadContract):
    # 格式版本。
    version: Literal["managed-patch-batch-run/v1"] = "managed-patch-batch-run/v1"
    # 整组ID。
    batch_id: UUID
    # 整组所属的Workspace ID。
    workspace_id: UUID
    # 被执行的整组计划的审批指纹。
    approval_fingerprint: Revision
    # 运行阶段：已开始或已结束。
    phase: Literal["started", "finished"]
    # 终止原因；只有`finished`时存在。
    stop_reason: StopReason | None = None
    # 失败原因码；`started`以及终止原因为`completed`、`interrupted`时必须为`None`。
    error_code: str | None = Field(default=None, max_length=128, pattern=r"^[a-z0-9_]+$")

    @model_validator(mode="after")
    def valid_terminal(self) -> Self:
        """阶段与终止原因一致，相应阶段不带错误码，序列化后不超过MAX_RUN_EVENT_BYTES。"""
        if (self.phase == "started") != (self.stop_reason is None):
            raise ValueError("运行阶段与终止原因不一致")
        if self.phase == "started" or self.stop_reason in {"completed", "interrupted"}:
            if self.error_code is not None:
                raise ValueError("该阶段不能携带执行错误")
        if len(self.model_dump_json().encode()) > MAX_RUN_EVENT_BYTES:
            raise ValueError("运行事件超过字节上限")
        return self


# 一个成员在整组运行后的状态与效果。
class BatchMemberEffect(ReadContract):
    # 成员的单文件计划ID。
    plan_id: UUID
    # 成员状态，不能是`rejected`。
    state: PatchState
    # 由状态推出的效果（`member_effect(state)`）。
    effect: MemberEffect
    # 成员的失败原因码；没有时为`None`。
    error_code: str | None = Field(default=None, max_length=128, pattern=r"^[a-z0-9_]+$")

    @model_validator(mode="after")
    def known_effect(self) -> Self:
        """状态不能是rejected，且效果等于member_effect(state)。"""
        if self.state == "rejected" or self.effect != member_effect(self.state):
            raise ValueError("成员效果与单文件事实不符")
        return self


def aggregate(members: tuple[BatchMemberEffect, ...]) -> BatchEffect:
    """汇总成员效果：有未知即unknown，全部已应用为applied，部分已应用为partial，否则not_applied。

    Args:
        members: 各成员的效果。

    Returns:
        整组效果，规则见`aggregate_effects`。
    """
    return aggregate_effects({member.effect for member in members})


def aggregate_effects(effects: set[MemberEffect]) -> BatchEffect:
    """把成员效果的集合汇总成整组效果。

    规则按顺序匹配：含`unknown`时为`unknown`；全部是`applied`时为`applied`；含`applied`时为
    `partial`；其余（包括空集合）为`not_applied`。

    Args:
        effects: 成员效果的集合。

    Returns:
        整组效果。
    """
    if "unknown" in effects:
        return "unknown"
    if effects == {"applied"}:
        return "applied"
    return "partial" if "applied" in effects else "not_applied"


# 整组运行的结果：运行记录、各成员效果与汇总效果。
class BatchExecutionResult(ReadContract):
    # 格式版本。
    version: Literal["managed-patch-batch-result/v1"] = "managed-patch-batch-result/v1"
    # 运行记录。
    run: BatchRunRecord
    # 各成员的效果，1～16个，计划ID互不相同。
    members: tuple[BatchMemberEffect, ...] = Field(min_length=1, max_length=MAX_BATCH_FILES)
    # 整组效果，必须等于`aggregate(members)`。
    effect: BatchEffect

    @model_validator(mode="after")
    def valid_effect(self) -> Self:
        """成员身份不重复且状态符合ordered_progress，汇总效果一致，正常完成必须全部已应用。"""
        if len({member.plan_id for member in self.members}) != len(self.members):
            raise ValueError("成员身份重复")
        ordered_progress(tuple(member.state for member in self.members))
        if self.effect != aggregate(self.members):
            raise ValueError("整组效果不一致")
        if self.run.stop_reason == "completed" and self.effect != "applied":
            raise ValueError("正常完成必须有全部已归因效果")
        return self
