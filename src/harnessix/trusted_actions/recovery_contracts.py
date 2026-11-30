"""可信Action恢复：定义Runtime栅栏、Route操作租约与低敏扫描合同。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from harnessix.domain.models import ContractModel
from harnessix.execution.contracts import canonical_digest
from harnessix.tools.contracts import Revision

# 一次Operation所处的阶段：首次执行，或对未知效果的对账。
ActionOperationPhase = Literal["execute", "reconcile"]
# active——执行器可能仍在运行；completed——持有者已提交结论；
# interrupted——持有者消失，由后来的宿主标记，Route同时进入unknown。
ActionOperationState = Literal["active", "completed", "interrupted"]


# 由审计库的runtime_owner()在取得宿主文件锁并把持久代次加一后签发；库里只存代次与Token摘要。
# 此后该Store的每次写入都先核对库里的代次与摘要仍等于这一份，旧宿主的写入因此被拒绝。
class ActionRuntimeFence(ContractModel):
    """一次产品Action Runtime所有权；原始Token只保存在当前宿主内存。"""

    spec_version: Literal["harnessix.action-runtime-fence/v1"] = "harnessix.action-runtime-fence/v1"
    generation: int = Field(ge=1)
    token: Revision = Field(repr=False)
    acquired_at: AwareDatetime


# 由claim_operation在把Route迁入running或reconciling的同一事务里写入；complete_operation与
# interrupt_operation把它改为终态，启动恢复扫描读取仍为active的记录。
# 校验器保证：期限晚于开始时间；终态必有带时区的完成时间；中断必须带原因码。
class ActionRouteOperation(ContractModel):
    """一次Execute/Reconcile的持久期限与Owner绑定。"""

    spec_version: Literal["harnessix.action-route-operation/v1"] = (
        "harnessix.action-route-operation/v1"
    )
    operation_id: UUID
    plan_id: UUID
    phase: ActionOperationPhase
    # 同一计划同一阶段内从1起递增；对账的尝试上限由Router配置。
    attempt: int = Field(ge=1, le=128)
    # Claim时宿主的Fence代次，以及本次Operation一次性Token的摘要。
    owner_generation: int = Field(ge=1)
    owner_token_sha256: Revision
    started_at: AwareDatetime
    # 绝对期限；Router等待执行器的时间以它为上限。
    deadline: AwareDatetime
    state: ActionOperationState = "active"
    # 完成时是失败码或终态名，中断时是中断原因。
    completion_code: str | None = Field(
        default=None,
        pattern=r"^[a-z][a-z0-9_]{0,127}$",
    )
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def complete_operation(self) -> Self:
        """校验期限晚于开始时间、终态带有含时区的完成时间，以及中断带有原因码。"""
        if self.deadline <= self.started_at:
            raise ValueError("Action Route操作截止时间无效")
        terminal = self.state != "active"
        if terminal != (self.completed_at is not None):
            raise ValueError("Action Route操作终态时间不完整")
        if self.completed_at is not None and self.completed_at.tzinfo is None:
            raise ValueError("Action Route操作终态时间缺少时区")
        if self.state == "interrupted" and self.completion_code is None:
            raise ValueError("中断Action Route操作缺少原因")
        return self


# claim_operation的返回值，只存在于发起这次执行或对账的协程里；提交结论时原样交回
# complete_operation，由它核对Token与库中摘要一致。
class ClaimedActionOperation(ContractModel):
    """当前宿主持有的操作能力；Token不会进入持久正文、日志或公开报告。"""

    operation: ActionRouteOperation
    token: Revision = Field(repr=False)


# 由产品启动恢复扫描（product_config/action_recovery.py）在核对审计库、Execution Plan库、Session、
# Process与Artifact之后生成，并存入产品Action库。只有计数，不含任何标识。
# 校验器保证：补写与不一致的Execution Plan数之和不超过扫描的Route数；过期Operation数不超过
# 活跃Operation数；report_sha256与内容一致。
class ActionRecoveryScanReport(ContractModel):
    """启动恢复前后的低敏完整性汇总，不包含Plan ID、路径或错误正文。"""

    spec_version: Literal["harnessix.action-recovery-scan/v1"] = "harnessix.action-recovery-scan/v1"
    owner_generation: int = Field(ge=1)
    scanned_routes: int = Field(ge=0)
    # Execution Plan库里缺失、已按审计库里的计划补写的条数；以及存在但与审计库不一致的条数。
    repaired_execution_plans: int = Field(ge=0)
    invalid_execution_plans: int = Field(ge=0)
    # 仍为active的Operation数，以及其中期限已过的条数。
    active_operations: int = Field(ge=0)
    expired_operations: int = Field(ge=0)
    # 没有对应的执行中Route的Process租约数。
    process_orphan_leases: int = Field(ge=0)
    # Session引用了但审计库里没有的计划数；产品内置Route里没有被任何Session引用的条数。
    session_orphan_references: int = Field(ge=0)
    routes_without_session_reference: int = Field(ge=0)
    # 没有被任何Session引用的Review或输出Artifact数。
    artifact_orphans: int = Field(ge=0)
    created_at: AwareDatetime
    report_sha256: Revision

    @model_validator(mode="after")
    def valid_report(self) -> Self:
        """校验各计数之间的包含关系，以及report_sha256与其余字段一致。"""
        if (
            self.repaired_execution_plans + self.invalid_execution_plans > self.scanned_routes
            or self.expired_operations > self.active_operations
            or self.report_sha256 != action_recovery_scan_report_digest(self)
        ):
            raise ValueError("Action恢复扫描报告不一致")
        return self


def action_recovery_scan_report_digest(report: ActionRecoveryScanReport) -> str:
    """计算扫描报告除`report_sha256`外全部字段的规范JSON摘要。"""
    return canonical_digest(
        report.model_dump(mode="json", exclude={"report_sha256"}, warnings="error")
    )
