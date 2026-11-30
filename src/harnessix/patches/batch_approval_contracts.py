"""宿主整组计划与决定；批准不等于执行许可已被消费。"""

from typing import Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from harnessix.domain.digests import digest
from harnessix.domain.models import ApprovalDecision
from harnessix.patches.batch_contracts import MAX_BATCH_FILES, PatchBatchManifest
from harnessix.patches.contracts import PatchManifest
from harnessix.tools.contracts import ReadContract, Revision

# 整组计划序列化后的字节上限；调用计划在此之上另留1 KiB（batch_bridge_contracts）。
MAX_BATCH_PLAN_BYTES = 64 * 1024
# 整组审批决定序列化后的字节上限。
MAX_BATCH_DECISION_BYTES = 16 * 1024
MAX_BATCH_METADATA_BYTES = 1024 * 1024


def member_request_id(
    workspace_id: UUID, batch_id: UUID, request_id: str, position: int, fingerprint: str
) -> str:
    """整组中一个成员的稳定请求ID：工作区、整组、整组请求ID、成员位置与成员清单指纹的摘要。"""
    return digest(
        (
            "managed-patch-batch-member/v1",
            str(workspace_id),
            str(batch_id),
            request_id,
            position,
            fingerprint,
        )
    )


# 整组中的一个成员：单文件计划身份、成员请求ID与成员审批指纹。
class PatchBatchMember(ReadContract):
    plan_id: UUID
    request_id: Revision
    approval_fingerprint: Revision


# 整组Patch的宿主计划：整组身份、清单与按清单顺序排列的成员；approval_fingerprint覆盖其余全部字段。
class ManagedPatchBatchPlan(ReadContract):
    version: Literal["managed-patch-batch-plan/v1"] = "managed-patch-batch-plan/v1"
    batch_id: UUID
    workspace_id: UUID
    request_id: str = Field(min_length=1, max_length=128)
    manifest: PatchBatchManifest
    members: tuple[PatchBatchMember, ...] = Field(min_length=1, max_length=MAX_BATCH_FILES)
    approval_fingerprint: Revision

    @model_validator(mode="after")
    def bound_members(self) -> Self:
        """校验成员绑定，任一不满足即校验失败。

        成员与清单文件一一对应且身份不重复，各成员的请求ID与审批指纹能由位置与清单重算得出；整组
        审批指纹一致；序列化后不超过MAX_BATCH_PLAN_BYTES。
        """
        has_unique_members = len({member.plan_id for member in self.members}) == len(self.members)
        if len(self.members) != len(self.manifest.files) or not has_unique_members:
            raise ValueError("组成员数量不匹配或身份重复")
        for position, (member, manifest) in enumerate(
            zip(self.members, self.manifest.files, strict=True)
        ):
            if not _is_member_bound(self, position, member, manifest):
                raise ValueError("组成员绑定不一致")
        if self.approval_fingerprint != digest(
            self.model_dump(mode="json", exclude={"approval_fingerprint"})
        ):
            raise ValueError("整组审批指纹不一致")
        if len(self.model_dump_json().encode()) > MAX_BATCH_PLAN_BYTES:
            raise ValueError("整组持久计划超过字节上限")
        return self


def _is_member_bound(
    plan: ManagedPatchBatchPlan, position: int, member: PatchBatchMember, manifest: PatchManifest
) -> bool:
    """判断成员的请求ID与审批指纹都能由它在整组中的位置与对应的清单项重算得出。

    请求ID不符时不再计算审批指纹。
    """
    expected_request_id = member_request_id(
        plan.workspace_id, plan.batch_id, plan.request_id, position, manifest.fingerprint
    )
    if member.request_id != expected_request_id:
        return False
    expected_fingerprint = digest(
        (str(plan.workspace_id), str(member.plan_id), member.request_id, manifest.fingerprint)
    )
    return member.approval_fingerprint == expected_fingerprint


# 整组计划及其审批决定（未决定时为空）。
class ManagedPatchBatchApproval(ReadContract):
    version: Literal["managed-patch-batch-approval/v1"] = "managed-patch-batch-approval/v1"
    plan: ManagedPatchBatchPlan
    decision: ApprovalDecision | None = None

    @model_validator(mode="after")
    def bounded_decision(self) -> Self:
        """决定序列化后不超过MAX_BATCH_DECISION_BYTES。"""
        if self.decision is not None and (
            len(self.decision.model_dump_json().encode()) > MAX_BATCH_DECISION_BYTES
        ):
            raise ValueError("整组审批决定超过字节上限")
        return self
