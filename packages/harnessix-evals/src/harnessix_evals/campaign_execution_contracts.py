"""Coding Eval Campaign的执行进度账本契约。"""

from __future__ import annotations

from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, model_validator

from harnessix.domain.models import ContractModel
from harnessix_evals.pricing import Amount, Currency

# Campaign 进度账本的状态：`ready`表示还没有完成任何 Trial；`running`表示正在执行下一个 Trial；
# `stopped`表示 Case 停止，必须带停止原因，重开时只返回原因、不再执行；`completed`表示 Campaign
# 报告已发布，必须带报告摘要。迁移：`ready`→`running`→`stopped`或`completed`；完成前缀可以在任何
# 未完成状态下按落盘的 Trial 证据补齐。
CampaignExecutionStatus = Literal["ready", "running", "stopped", "completed"]
# Case 内的停止原因：`fee_limit_reached`为合同保留的取值，内置 Case 执行器不产生；`cost_unknown`表示
# 某个 Trial 的成本不完整；`evidence_missing`表示固定 Profile 调用缺少可信终态
# （`eval_baseline_invalid`）。
CampaignStopReason = Literal["fee_limit_reached", "cost_unknown", "evidence_missing"]


# 本模块合同的基类：拒绝未知字段、实例不可变、不做类型强转、拒绝 NaN 与无穷大。
# 子类的 JSON Schema 由`scripts/generate_specs.py`生成到`spec/`。
class CampaignExecutionContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


# Case 内的 Campaign 进度账本（Schema
# 为`spec/coding-eval-campaign-execution-state-v1.schema.json`），
# 由`task_pack_execution.TaskPackCaseExecutor`以 0600 权限写在 Case 目录的`campaign-state.json`（读
# 取上限 256 KiB）。状态与迁移见`CampaignExecutionStatus`。
class CodingEvalCampaignExecutionState(CampaignExecutionContract):
    """Campaign进度账本；完成前缀之外的运行不得被视为已结算。"""

    # 进度账本合同版本，固定为`harnessix.coding-eval-campaign-execution-state/v1`。
    spec_version: Literal["harnessix.coding-eval-campaign-execution-state/v1"] = (
        "harnessix.coding-eval-campaign-execution-state/v1"
    )
    # Campaign ID，必须等于计划的 Campaign ID。
    campaign_id: UUID
    # Campaign 计划指纹。
    plan_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 执行指纹：Pack 身份与摘要、Case、任务指纹、Profile 摘要、Campaign 计划指纹，
    # 以及调用方可选提供的 Provider 绑定摘要组成的对象的规范 JSON SHA-256；重开时不相等即拒绝。
    execution_config_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 账本状态，取值与迁移见`CampaignExecutionStatus`。
    status: CampaignExecutionStatus
    # 已完成并结算的 Run ID，最多 20 个，不重复，必须是计划 Run ID 顺序的前缀。
    completed_run_ids: tuple[UUID, ...] = Field(max_length=20)
    # 已知金额的币种，等于价格快照的币种。
    known_cost_currency: Currency
    # 已完成前缀的累计已知金额，十进制金额字符串；初始为`0`。
    known_cost_amount: Amount
    # 停止原因；`stopped`状态必须有值，其他状态必须为`None`。
    stop_reason: CampaignStopReason | None = None
    # 已发布 Campaign 报告的 SHA-256；只有`completed`状态有值。
    report_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # 账本创建时间，带时区。
    started_at: AwareDatetime
    # 最后更新时间，带时区，不早于`started_at`。
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def state_shape(self) -> Self:
        """校验账本各字段与状态一致。

        已完成 Run ID 重复时报“Campaign已完成运行ID必须唯一”；更新时间早于开始时间时报“Campaign更新
        时间早于开始时间”；`ready`状态已有完成运行时报“Campaign ready状态不能已有完成运行”；
        状态是否为`stopped`与是否有停止原因不一致时报“Campaign停止状态与原因不一致”；状态是否为`completed`与是否有
        报告摘要不一致时报“Campaign完成状态与报告摘要不一致”。
        """
        if len(set(self.completed_run_ids)) != len(self.completed_run_ids):
            raise ValueError("Campaign已完成运行ID必须唯一")
        if self.updated_at < self.started_at:
            raise ValueError("Campaign更新时间早于开始时间")
        if self.status == "ready" and self.completed_run_ids:
            raise ValueError("Campaign ready状态不能已有完成运行")
        if (self.status == "stopped") != (self.stop_reason is not None):
            raise ValueError("Campaign停止状态与原因不一致")
        if (self.status == "completed") != (self.report_sha256 is not None):
            raise ValueError("Campaign完成状态与报告摘要不一致")
        return self
