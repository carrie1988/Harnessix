"""历史单文件受管Patch的调用绑定：把一次apply_patch调用绑定到后端计划。

Agent Event v6起的写审批（`PatchApprovalRequestContent`）引用它；不是模型输入。
"""

from typing import Literal, Self
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from harnessix.domain.digests import digest
from harnessix.patches.contracts import PatchManifest, patch_path
from harnessix.patches.managed_contracts import PatchState
from harnessix.tools.contracts import ReadContract, Revision

# 调用请求ID摘要里的策略标签。
BRIDGE_POLICY = "managed-patch-call/v1"


def call_request_id(thread_id: UUID, turn_id: UUID, call_id: UUID, fingerprint: str) -> str:
    """一次调用的稳定请求ID：策略标签、Thread、Turn、调用ID与调用指纹的摘要。

    Args:
        thread_id: 调用所在的Thread。
        turn_id: 调用所在的Turn。
        call_id: 工具调用ID。
        fingerprint: 调用指纹。

    Returns:
        摘要字符串；同一调用总是得到同一个ID。
    """
    return digest((BRIDGE_POLICY, str(thread_id), str(turn_id), str(call_id), fingerprint))


# 一次apply_patch调用的受管Patch计划：调用归属与指纹、稳定请求ID、后端计划身份与清单，以及覆盖其余
# 字段的审批指纹（审批请求的request_fingerprint等于它）。
class ManagedPatchCallPlan(ReadContract):
    # 格式版本。
    version: Literal["managed-patch-call/v1"] = "managed-patch-call/v1"
    # 调用所在的Thread。
    thread_id: UUID
    # 调用所在的Turn。
    turn_id: UUID
    # 工具调用ID。
    call_id: UUID
    # 调用指纹。
    call_fingerprint: Revision
    # 稳定请求ID，必须等于`call_request_id`由上面四项算出的值。
    request_id: Revision
    # 后端计划所属的Workspace ID。
    workspace_id: UUID
    # 后端计划ID。
    plan_id: UUID
    # 单文件计划清单。
    manifest: PatchManifest
    # Workspace ID、计划ID、请求ID与清单指纹的摘要。
    backend_fingerprint: Revision
    # 除自身外全部字段的摘要。
    approval_fingerprint: Revision

    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        """请求ID、后端指纹与审批指纹都必须能由计划的其余字段重算得出。"""
        if self.request_id != call_request_id(
            self.thread_id, self.turn_id, self.call_id, self.call_fingerprint
        ):
            raise ValueError("Patch 稳定请求与调用归属不一致")
        if self.backend_fingerprint != digest(
            (str(self.workspace_id), str(self.plan_id), self.request_id, self.manifest.fingerprint)
        ):
            raise ValueError("Patch 后端指纹与计划不一致")
        if self.approval_fingerprint != digest(
            self.model_dump(mode="json", exclude={"approval_fingerprint"})
        ):
            raise ValueError("Patch 审批指纹与调用计划不一致")
        return self


# 单文件受管Patch的公开输出：路径、状态与前后镜像摘要。
class ManagedPatchOutput(ReadContract):
    # 格式版本。
    version: Literal["managed-patch-output/v1"] = "managed-patch-output/v1"
    # 文件路径。
    path: str = Field(min_length=1, max_length=1024)
    # Patch状态。
    state: PatchState
    # 前镜像的SHA-256。
    before_sha256: Revision
    # 后镜像的SHA-256。
    after_sha256: Revision

    # `path`字段的校验器，见`patch_path`。
    _path = field_validator("path")(patch_path)
