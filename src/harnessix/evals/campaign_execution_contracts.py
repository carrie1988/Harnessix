"""Coding Eval Campaign的执行进度账本契约。"""

from __future__ import annotations

from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, model_validator

from harnessix.domain.models import ContractModel
from harnessix.models.pricing import Amount, Currency

CampaignExecutionStatus = Literal["ready", "running", "stopped", "completed"]
CampaignStopReason = Literal["fee_limit_reached", "cost_unknown", "evidence_missing"]


class CampaignExecutionContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class CodingEvalCampaignExecutionState(CampaignExecutionContract):
    """Campaign进度账本；完成前缀之外的运行不得被视为已结算。"""

    spec_version: Literal["harnessix.coding-eval-campaign-execution-state/v1"] = (
        "harnessix.coding-eval-campaign-execution-state/v1"
    )
    campaign_id: UUID
    plan_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    execution_config_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: CampaignExecutionStatus
    completed_run_ids: tuple[UUID, ...] = Field(max_length=20)
    known_cost_currency: Currency
    known_cost_amount: Amount
    stop_reason: CampaignStopReason | None = None
    report_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    started_at: AwareDatetime
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def state_shape(self) -> Self:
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
