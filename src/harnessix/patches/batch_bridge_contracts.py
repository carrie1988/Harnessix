"""整组宿主调用绑定与公开效果；独立于旧单文件和 Agent v6 契约。"""

from typing import Literal, Self
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from harnessix.domain.digests import digest
from harnessix.patches.batch_approval_contracts import MAX_BATCH_PLAN_BYTES, ManagedPatchBatchPlan
from harnessix.patches.batch_contracts import MAX_BATCH_FILES
from harnessix.patches.batch_run_contracts import (
    BatchEffect,
    MemberEffect,
    StopReason,
    aggregate_effects,
    member_effect,
    ordered_progress,
)
from harnessix.patches.contracts import patch_path
from harnessix.patches.managed_contracts import PatchState
from harnessix.tools.contracts import ReadContract, Revision

# 整组调用请求ID摘要里的策略标签。
BATCH_BRIDGE_POLICY = "managed-patch-batch-call/v1"
# 整组调用计划的字节上限：整组计划上限加1 KiB的调用绑定字段。
MAX_BATCH_CALL_BYTES = MAX_BATCH_PLAN_BYTES + 1024
# 整组公开输出序列化后的字节上限。
MAX_BATCH_OUTPUT_BYTES = 48 * 1024


def batch_call_request_id(thread_id: UUID, turn_id: UUID, call_id: UUID, fingerprint: str) -> str:
    """一次apply_patch_batch调用的稳定请求ID；整组后端计划的request_id必须等于它。

    Args:
        thread_id: 调用所在的Thread。
        turn_id: 调用所在的Turn。
        call_id: 工具调用ID。
        fingerprint: 调用指纹。

    Returns:
        摘要字符串。
    """
    return digest((BATCH_BRIDGE_POLICY, str(thread_id), str(turn_id), str(call_id), fingerprint))


# 一次apply_patch_batch调用的受管计划：调用归属与指纹、整组后端计划，以及覆盖其余字段的审批指纹
# （整组审批请求的request_fingerprint等于它）。
class ManagedPatchBatchCallPlan(ReadContract):
    # 格式版本。
    version: Literal["managed-patch-batch-call/v1"] = "managed-patch-batch-call/v1"
    # 调用所在的Thread。
    thread_id: UUID
    # 调用所在的Turn。
    turn_id: UUID
    # 工具调用ID。
    call_id: UUID
    # 调用指纹。
    call_fingerprint: Revision
    # 整组后端计划。
    backend: ManagedPatchBatchPlan
    # 除自身外全部字段的摘要。
    approval_fingerprint: Revision

    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        """后端计划的请求ID由调用归属重算得出，审批指纹一致，序列化后不超过MAX_BATCH_CALL_BYTES。"""
        if self.backend.request_id != batch_call_request_id(
            self.thread_id, self.turn_id, self.call_id, self.call_fingerprint
        ):
            raise ValueError("整组稳定请求与调用不一致")
        if self.approval_fingerprint != digest(
            self.model_dump(mode="json", exclude={"approval_fingerprint"})
        ):
            raise ValueError("整组调用审批指纹不一致")
        if len(self.model_dump_json().encode()) > MAX_BATCH_CALL_BYTES:
            raise ValueError("整组调用计划超过字节上限")
        return self


# 整组公开输出里的一个文件：路径、状态、效果与前后镜像摘要。
class BatchFileOutput(ReadContract):
    # 文件路径。
    path: str = Field(min_length=1, max_length=1024)
    # 成员状态，不能是`rejected`。
    state: PatchState
    # 由状态推出的效果（`member_effect(state)`）。
    effect: MemberEffect
    # 前镜像的SHA-256。
    before_sha256: Revision
    # 后镜像的SHA-256。
    after_sha256: Revision

    # `path`字段的校验器，见`patch_path`。
    _path = field_validator("path")(patch_path)

    @model_validator(mode="after")
    def validate_effect(self) -> Self:
        """状态不能是rejected，且效果等于member_effect(state)。"""
        if self.state == "rejected" or self.effect != member_effect(self.state):
            raise ValueError("公开成员效果与状态不一致")
        return self


# 整组Patch的公开输出（Tool Result的output）：运行阶段、终止原因、整组效果与各文件；
# thread.patch_batch_effects核对它与私有效果证据一致。
class ManagedPatchBatchOutput(ReadContract):
    # 格式版本。
    version: Literal["managed-patch-batch-output/v1"] = "managed-patch-batch-output/v1"
    # 运行阶段：未开始、已开始、已结束。
    phase: Literal["not_started", "started", "finished"]
    # 终止原因；只有`finished`时存在。
    stop_reason: StopReason | None = None
    # 整组效果，等于成员效果的汇总。
    effect: BatchEffect
    # 各文件的输出，1～16个，路径互不相同。
    files: tuple[BatchFileOutput, ...] = Field(min_length=1, max_length=MAX_BATCH_FILES)

    @model_validator(mode="after")
    def validate_summary(self) -> Self:
        """校验公开摘要自洽，任一不满足即校验失败。

        路径不重复；成员状态符合ordered_progress；整组效果由成员效果汇总；finished当且仅当有终止
        原因；未开始时成员都是pending；正常完成必须全部已应用；序列化后不超过MAX_BATCH_OUTPUT_BYTES。
        """
        if len({f.path for f in self.files}) != len(self.files):
            raise ValueError("公开成员路径重复")
        ordered_progress(tuple(f.state for f in self.files))
        _check_effect_and_phase(self)
        if len(self.model_dump_json().encode()) > MAX_BATCH_OUTPUT_BYTES:
            raise ValueError("公开整组结果超过字节上限")
        return self


def _check_effect_and_phase(output: ManagedPatchBatchOutput) -> None:
    """整组效果、运行阶段与终止原因互相一致，不一致时抛出`ValueError`。

    整组效果等于成员效果的汇总（`aggregate_effects`）；阶段为`finished`当且仅当有终止原因；
    `not_started`时所有成员都是`pending`；终止原因为`completed`时整组效果必须是`applied`。

    Args:
        output: 待检查的公开输出。

    Raises:
        ValueError: 任一条件不成立。
    """
    expected_effect = aggregate_effects({f.effect for f in output.files})
    is_finished = output.phase == "finished"
    if output.effect != expected_effect or is_finished != (output.stop_reason is not None):
        raise ValueError("公开整组效果或终止阶段不一致")
    if output.phase == "not_started" and any(f.state != "pending" for f in output.files):
        raise ValueError("未消费整组不能带成员执行事实")
    if output.stop_reason == "completed" and output.effect != "applied":
        raise ValueError("正常完成必须全部已应用")
