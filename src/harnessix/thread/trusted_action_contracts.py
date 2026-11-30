"""Trusted Action在Thread里的持久投影（Agent Event v20起）：审批请求Item与Tool Result上的效果证据。

另含审批前由宿主Review提供者生成的有界可见证据`TrustedActionReview`。
"""

from __future__ import annotations

from typing import Any, Literal, Self
from uuid import UUID

from pydantic import Field, SerializerFunctionWrapHandler, model_serializer, model_validator

from harnessix.artifacts.contracts import ArtifactRef
from harnessix.domain.models import ApprovalOutcome, ApprovalRecord, ContractModel
from harnessix.tools.contracts import Revision


# Trusted Action的效果证据，写在`ToolResultContent.trusted_action`里（Agent Event v20起）。
# 由Trusted Action网关在Action有结论时写入，或由重启恢复以`unknown`补写（`origin=recovery`）；
# Reducer用`trusted_action_reducer.validate_trusted_action_effect`核对它属于该调用。
class TrustedActionEffect(ContractModel):
    """Session内的有界Trusted Action终态；完整正文只由Artifact保存。"""

    # 证据格式版本，固定为`harnessix.agent-trusted-action-effect/v1`。
    spec_version: Literal["harnessix.agent-trusted-action-effect/v1"] = (
        "harnessix.agent-trusted-action-effect/v1"
    )
    # Router计划的执行Plan ID，必须等于由调用身份导出的ID
    # （`approvals.trusted_action_invocation_id`）与所在Tool Result的`action_id`。
    plan_id: UUID
    # Router计划的指纹（64位小写十六进制）；调用有审批时必须等于审批请求的`plan_fingerprint`。
    plan_fingerprint: Revision
    # Action的终态：`succeeded`、`failed`对应同名的结果结论；`unknown`与`manual_intervention`
    # （需要人工介入）都对应结果结论`unknown`。
    state: Literal["succeeded", "failed", "unknown", "manual_intervention"]
    # 证据来源：`execution`由执行路径发布，只能在`EXECUTING_TOOLS`；`recovery`由重启恢复补写。
    origin: Literal["execution", "recovery"]
    # Action完整输出正文的SHA-256（64位小写十六进制），正文保存在Artifact里；None表示没有完整
    # 正文（例如恢复补写的证据）。
    artifact_sha256: Revision | None = None


# Trusted Action审批请求Item的正文（Agent Event v20起），由Trusted Action网关在`EXECUTING_TOOLS`
# 为当前第一个未结算调用生成；审批决定由Router记录后投影进来，Item完成时写入`decision`与
# `route_state`，其余字段不可改变。
class TrustedActionApprovalRequestContent(ContractModel):
    """Router权威计划在Agent Session中的最小审批投影。"""

    # 判别字段，固定为`trusted_action_approval_request`。
    kind: Literal["trusted_action_approval_request"] = "trusted_action_approval_request"
    # 审批请求的ID，由`plan_id`确定性导出（UUIDv5），在Turn的审批Item之间唯一。
    approval_id: UUID
    # 被审批的调用ID，必须是生成审批时的第一个未结算调用。
    call_id: UUID
    # 审批的呈现方式：`tool`普通工具调用；`patch_batch`整组修改，必须带`diff_artifact`；`process`
    # 命令执行，不能带`diff_artifact`。
    presentation: Literal["tool", "patch_batch", "process"]
    # Router计划的执行Plan ID，必须等于由调用身份导出的ID
    # （`approvals.trusted_action_invocation_id`）。
    plan_id: UUID
    # Router计划的指纹（64位小写十六进制）。
    plan_fingerprint: Revision
    # Router计划执行部分的指纹（64位小写十六进制）。
    execution_fingerprint: Revision
    # 审批请求指纹，必须等于`approvals.trusted_action_request_fingerprint`的重算值；审批决定也
    # 必须绑定它。
    request_fingerprint: Revision
    # 作出路由决定的策略ID，1 至 256 个字符。
    policy_id: str = Field(min_length=1, max_length=256)
    # 该策略的版本，1 至 128 个字符。
    policy_version: str = Field(min_length=1, max_length=128)
    # Router里这条Action路由的状态投影：未决定时只能是`pending_approval`（默认）；写入决定时取
    # Router当时的状态，拒绝决定必须对应`denied`，批准决定不能是`denied`。
    route_state: Literal[
        "pending_approval",
        "ready",
        "denied",
        "running",
        "succeeded",
        "failed",
        "unknown",
        "reconciling",
        "manual_intervention",
    ] = "pending_approval"
    # 审批决定：开始时为None；以`COMPLETED`完成时带上Router记录的决定，指纹等于
    # `request_fingerprint`，决定时间等于事件时间并早于Turn时限。
    decision: ApprovalRecord | None = None
    # 供审批人查看的完整Diff Artifact；只有`patch_batch`呈现必须带，`process`呈现不能带；
    # None表示没有，序列化时省略。
    diff_artifact: ArtifactRef | None = None

    @model_serializer(mode="wrap")
    def serialize_request(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """diff_artifact为空时不输出该字段，使不带Diff Artifact的请求的JSON里没有这个键。

        Args:
            handler: pydantic提供的默认序列化函数。

        Returns:
            默认序列化结果；`diff_artifact`为None时去掉该键。
        """
        data: dict[str, Any] = handler(self)
        if self.diff_artifact is None:
            data.pop("diff_artifact", None)
        return data

    @model_validator(mode="after")
    def bound_projection(self) -> Self:
        """校验投影自洽，任一不满足即校验失败。

        整组Patch审批必须带Diff Artifact，Process审批不能带；未决定时只能是pending_approval；决定
        必须绑定本请求指纹，且拒绝与denied一一对应；序列化后不超过16384字节。

        拒绝时抛出`ValueError`，消息依次为：`Patch审批必须携带完整Diff Artifact`、`Process审批不能
        携带Diff Artifact`、`未决定审批只能投影pending_approval`、`Trusted Action决定与请求或Router
        状态不一致`、`Trusted Action审批投影超过字节上限`（序列化后的UTF-8字节数超过 16384）。
        """
        if self.presentation == "patch_batch" and self.diff_artifact is None:
            raise ValueError("Patch审批必须携带完整Diff Artifact")
        if self.presentation == "process" and self.diff_artifact is not None:
            raise ValueError("Process审批不能携带Diff Artifact")
        if self.decision is None:
            if self.route_state != "pending_approval":
                raise ValueError("未决定审批只能投影pending_approval")
        elif self.decision.request_fingerprint != self.request_fingerprint or (
            self.decision.outcome is ApprovalOutcome.REJECTED
        ) != (self.route_state == "denied"):
            raise ValueError("Trusted Action决定与请求或Router状态不一致")
        if len(self.model_dump_json().encode()) > 16_384:
            raise ValueError("Trusted Action审批投影超过字节上限")
        return self


# 审批前由宿主的Review提供者生成、交给Trusted Action网关的可见证据（不写入事件）；网关把其中的
# Diff Artifact放进审批请求。
class TrustedActionReview(ContractModel):
    """审批前生成的有界可见证据；Gateway不直接依赖Artifact子系统。"""

    # 供审批人查看的完整Diff Artifact；None表示没有。`patch_batch`呈现缺少它时，网关以
    # `trusted_action_review_missing`拒绝；`process`呈现带了它时，网关以
    # `trusted_action_review_invalid`拒绝。
    diff_artifact: ArtifactRef | None = None
