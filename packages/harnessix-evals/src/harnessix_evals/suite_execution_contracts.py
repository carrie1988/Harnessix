"""Coding Eval Suite执行配置、恢复状态和白名单结果契约。"""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, field_validator, model_validator

from harnessix.domain.models import ContractModel
from harnessix_evals.campaign_contracts import CodingEvalCampaignPlan
from harnessix_evals.pricing import Amount, Currency, amount_units, content_digest
from harnessix_evals.suite_contracts import (
    CodingEvalSuiteCaseReport,
    CodingEvalSuitePlan,
)

# Suite 进度账本的状态：`ready`表示尚未开始任何 Case；`running`表示正在执行`current_case_id`；
# `stopped`表示在 Case 内或 Case 之间停止，必须带停止原因；`completed`表示 Suite 报告已发布。
# 迁移：`ready`→`running`；`running`→`running`（下一个 Case）、`stopped`或`completed`；
# `stopped`→`running`（以`resume=True`重开且边界检查通过）。
SuiteExecutionStatus = Literal["ready", "running", "stopped", "completed"]
# Suite 停止的原因：`cancelled`是取消令牌在 Case 执行中触发；`fee_limit_reached`是累计已知金额
# 达到停止线且仍有未执行的 Case；`cost_unknown`是某个 Trial 的成本不完整；`evidence_missing`是固定
# Profile 调用缺少可信终态；`runtime_failed`是合同保留给 Case 端口的原因，内置 Case 端口不产生。
SuiteStopReason = Literal[
    "cancelled",
    "fee_limit_reached",
    "cost_unknown",
    "evidence_missing",
    "runtime_failed",
]
# Case 端口返回的原因：`completed`表示 Case 完成并带 Case 报告，其余取值与`SuiteStopReason`相同。
SuiteCaseRunReason = Literal[
    "completed",
    "cancelled",
    "fee_limit_reached",
    "cost_unknown",
    "evidence_missing",
    "runtime_failed",
]
# Suite 执行器返回给调用方的原因：`completed`表示 Suite 报告已发布，其余取值与`SuiteStopReason`
# 相同。
SuiteRunReason = Literal[
    "completed",
    "cancelled",
    "fee_limit_reached",
    "cost_unknown",
    "evidence_missing",
    "runtime_failed",
]


# 本模块全部 Suite 执行合同的基类：拒绝未知字段、实例不可变、不做类型强转、拒绝 NaN 与无穷大。
# 子类的 JSON Schema 由`scripts/generate_specs.py`生成到`spec/`。
class SuiteExecutionContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


# Suite 执行配置（Schema 为`spec/coding-eval-suite-run-config-v1.schema.json`），由调用脚本组合
# （离线 Suite 用`task_pack_suite.build_task_pack_offline_suite_config`）后交给
# `suite_execution.run_coding_eval_suite`；配置本身不写盘，它的指纹进入进度账本的执行指纹。
class CodingEvalSuiteRunConfig(SuiteExecutionContract):
    """可信宿主提供的Suite执行配置；不保存Provider凭据或动态命令。"""

    # 执行配置合同版本，固定为`harnessix.coding-eval-suite-run-config/v1`。
    spec_version: Literal["harnessix.coding-eval-suite-run-config/v1"] = (
        "harnessix.coding-eval-suite-run-config/v1"
    )
    # Suite 计划，执行时写入或核对`suite-plan.json`。
    plan: CodingEvalSuitePlan
    # 每个 Case 的 Campaign 计划，5 到 50 个，顺序与`plan.cases`一一对应。
    campaign_plans: tuple[CodingEvalCampaignPlan, ...] = Field(min_length=5, max_length=50)
    # Suite 私有运行根目录，必须是绝对路径、不含 NUL，1 到 4096 个字符；校验时解析为真实路径。
    work_root: str = Field(min_length=1, max_length=4096)
    # 费用停止线的币种，必须与每个 Campaign 计划价格快照的币种相同。
    fee_stop_currency: Currency
    # 费用停止线，十进制金额字符串，必须大于 0；累计已知金额达到它且仍有未执行的 Case 时，Suite 在
    # Case 之间停止为`fee_limit_reached`。
    fee_stop_amount: Amount

    @field_validator("work_root")
    @classmethod
    def canonical_absolute_path(cls, value: str) -> str:
        """要求运行根目录是不含 NUL 的绝对路径，并返回解析符号链接后的规范路径。

        不满足时报“Suite私有运行目录必须是绝对路径”。路径不需要已经存在。
        """
        if "\x00" in value or not Path(value).is_absolute():
            raise ValueError("Suite私有运行目录必须是绝对路径")
        return str(Path(value).resolve(strict=False))

    @model_validator(mode="after")
    def fixed_execution_scope(self) -> Self:
        """校验配置的执行范围固定且自洽。

        Campaign 计划数与 Case 数不等时报“Suite Case与Campaign计划数量不一致”；任一 Campaign 计划的
        指纹、任务身份与 Case 计划不符、环境与 Suite 计划不同、或创建时间晚于 Suite 计划时报
        “Suite Case与Campaign计划身份不一致”；价格币种与停止线币种不同时报“Suite Campaign价格币种与
        停止线不一致”；全部 Run ID 有重复时报“Suite全部Campaign的Run ID必须唯一”；
        停止线不大于 0 时报“Suite费用停止线必须大于零”。
        """
        if len(self.campaign_plans) != len(self.plan.cases):
            raise ValueError("Suite Case与Campaign计划数量不一致")
        run_ids: list[UUID] = []
        for case, campaign in zip(self.plan.cases, self.campaign_plans, strict=True):
            if (
                case.campaign_plan_fingerprint != campaign.fingerprint
                or case.task_id != campaign.task_id
                or case.task_version != campaign.task_version
                or case.task_fingerprint != campaign.task_fingerprint
                or campaign.environment != self.plan.environment
                or campaign.created_at > self.plan.created_at
            ):
                raise ValueError("Suite Case与Campaign计划身份不一致")
            if campaign.price.currency != self.fee_stop_currency:
                raise ValueError("Suite Campaign价格币种与停止线不一致")
            run_ids.extend(campaign.run_ids)
        if len(run_ids) != len(set(run_ids)):
            raise ValueError("Suite全部Campaign的Run ID必须唯一")
        if amount_units(self.fee_stop_amount) <= 0:
            raise ValueError("Suite费用停止线必须大于零")
        return self

    @property
    def fingerprint(self) -> str:
        """配置指纹：整个配置按 JSON 模式导出后键排序、无空白编码的 SHA-256，64 位小写十六进制。"""
        return content_digest(self)


# Case 端口（`SuiteCaseExecutor`）返回的结果（Schema 为
# `spec/coding-eval-suite-case-run-result-v1.schema.json`），只在内存中传给 Suite 执行器，不写盘；
# 执行器会把它导出再按严格模式重新解析。原因为`completed`时必须带 Case 报告，否则不能带。
class CodingEvalSuiteCaseRunResult(SuiteExecutionContract):
    """Case执行适配器只返回稳定原因或完整脱敏证据。"""

    # 结果合同版本，固定为`harnessix.coding-eval-suite-case-run-result/v1`。
    spec_version: Literal["harnessix.coding-eval-suite-case-run-result/v1"] = (
        "harnessix.coding-eval-suite-case-run-result/v1"
    )
    # Case ID，必须等于执行器请求的 Case。
    case_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    # 结果原因，取值见`SuiteCaseRunReason`。
    reason: SuiteCaseRunReason
    # Case 报告；只有`completed`时有值，且其`case_id`必须等于本结果的`case_id`。
    report: CodingEvalSuiteCaseReport | None = None

    @model_validator(mode="after")
    def result_shape(self) -> Self:
        """校验原因与报告的存在性一致，且报告属于同一个 Case。

        原因是否为`completed`与是否带报告不一致时报“Suite Case完成原因与报告存在性不一致”；
        报告的 Case ID 不同时报“Suite Case结果与报告身份不一致”。
        """
        if (self.reason == "completed") != (self.report is not None):
            raise ValueError("Suite Case完成原因与报告存在性不一致")
        if self.report is not None and self.report.case_id != self.case_id:
            raise ValueError("Suite Case结果与报告身份不一致")
        return self


# Suite 进度账本（Schema 为`spec/coding-eval-suite-execution-state-v1.schema.json`），以 0600 权限
# 写在运行根目录的`suite-state.json`（读取上限 512 KiB），只有 Suite 执行器读写。状态与迁移见
# `SuiteExecutionStatus`；每次进入执行器都按固定配置核对它，并用 Case 报告的连续前缀补齐它。
class CodingEvalSuiteExecutionState(SuiteExecutionContract):
    """Suite进度账本；只有连续完成前缀可进入聚合。"""

    # 进度账本合同版本，固定为`harnessix.coding-eval-suite-execution-state/v1`。
    spec_version: Literal["harnessix.coding-eval-suite-execution-state/v1"] = (
        "harnessix.coding-eval-suite-execution-state/v1"
    )
    # Suite ID，必须等于配置里计划的 Suite ID。
    suite_id: UUID
    # Suite 计划指纹。
    plan_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 执行指纹：没有宿主绑定摘要时等于配置指纹；有时是配置指纹与宿主绑定摘要组合后的摘要
    # （见`suite_execution.suite_execution_fingerprint`）。重开时不相等即拒绝。
    execution_config_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 账本状态，取值与迁移见`SuiteExecutionStatus`。
    status: SuiteExecutionStatus
    # 已完成的 Case ID，最多 50 个，不重复，必须是计划 Case 顺序的前缀。
    completed_case_ids: tuple[str, ...] = Field(max_length=50)
    # 正在执行或停止时所在的 Case ID；只能是下一个未完成的 Case 或`None`。在 Case 之间停止、
    # Case 刚完成或`completed`状态下为`None`；`ready`状态下必须为`None`。
    current_case_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    # 已知金额的币种，等于费用停止线的币种。
    known_cost_currency: Currency
    # 已完成前缀的累计已知金额，十进制金额字符串；初始为`0`。
    known_cost_amount: Amount
    # 停止原因；`stopped`状态必须有值，其他状态必须为`None`。
    stop_reason: SuiteStopReason | None = None
    # 已发布 Suite 报告的规范 JSON SHA-256；只有`completed`状态有值。
    report_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # 账本创建时间，带时区。
    started_at: AwareDatetime
    # 最后更新时间，带时区，不早于`started_at`。
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def state_shape(self) -> Self:
        """校验账本各字段与状态一致。

        已完成 Case ID 重复时报“Suite已完成Case ID必须唯一”；更新时间早于开始时间时报“Suite更新时间
        早于开始时间”；`ready`状态已有进度时报“Suite ready状态不能已有Case进度”；
        状态是否为`stopped`与是否有停止原因不一致时报“Suite停止状态与原因不一致”；
        状态是否为`completed`与是否有报告摘要不一致时报“Suite完成状态与报告摘要不一致”；
        `completed`状态保留当前 Case 时报“Suite完成状态不能保留当前Case”。
        """
        if len(self.completed_case_ids) != len(set(self.completed_case_ids)):
            raise ValueError("Suite已完成Case ID必须唯一")
        if self.updated_at < self.started_at:
            raise ValueError("Suite更新时间早于开始时间")
        if self.status == "ready" and (self.completed_case_ids or self.current_case_id):
            raise ValueError("Suite ready状态不能已有Case进度")
        if (self.status == "stopped") != (self.stop_reason is not None):
            raise ValueError("Suite停止状态与原因不一致")
        if (self.status == "completed") != (self.report_sha256 is not None):
            raise ValueError("Suite完成状态与报告摘要不一致")
        if self.status == "completed" and self.current_case_id is not None:
            raise ValueError("Suite完成状态不能保留当前Case")
        return self


# Suite 执行器返回给调用方的结果（Schema 为`spec/coding-eval-suite-run-report-v1.schema.json`），
# 只在内存中返回，不写盘；只含身份、计数、原因与已知金额，不含任何证据正文。
class CodingEvalSuiteRunReport(SuiteExecutionContract):
    """调用面只暴露身份、计数、停止原因与已知费用。"""

    # 结果合同版本，固定为`harnessix.coding-eval-suite-run-report/v1`。
    spec_version: Literal["harnessix.coding-eval-suite-run-report/v1"] = (
        "harnessix.coding-eval-suite-run-report/v1"
    )
    # 本次进入结束时的原因，取值见`SuiteRunReason`。
    reason: SuiteRunReason
    # Suite ID。
    suite_id: UUID
    # 计划的 Case 数，5 到 50。
    scheduled_cases: int = Field(ge=5, le=50)
    # 已完成的 Case 数，0 到 50，不超过`scheduled_cases`。
    completed_cases: int = Field(ge=0, le=50)
    # 停止时所在的 Case ID；在 Case 之间停止或已完成时为`None`。
    current_case_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    # Suite 报告是否已发布；只有原因为`completed`时为真。
    report_published: bool = False
    # 已知金额的币种，等于费用停止线的币种。
    known_cost_currency: Currency
    # 已完成前缀的累计已知金额，十进制金额字符串。
    known_cost_amount: Amount

    @model_validator(mode="after")
    def report_shape(self) -> Self:
        """校验结果的计数与原因一致。

        完成数超过计划数时报“Suite完成Case数超过计划”；原因为`completed`但未发布报告或完成数不等于计
        划数时报“Suite完成结果必须已发布全部Case报告”，保留当前 Case 时报“Suite完成结果不能保留当
        前Case”；原因不是`completed`却声称已发布报告时报“Suite未完成结果不能声称已发布报告”。
        """
        if self.completed_cases > self.scheduled_cases:
            raise ValueError("Suite完成Case数超过计划")
        if self.reason == "completed":
            if not self.report_published or self.completed_cases != self.scheduled_cases:
                raise ValueError("Suite完成结果必须已发布全部Case报告")
            if self.current_case_id is not None:
                raise ValueError("Suite完成结果不能保留当前Case")
        elif self.report_published:
            raise ValueError("Suite未完成结果不能声称已发布报告")
        return self
