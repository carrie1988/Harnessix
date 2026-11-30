"""系统无关的四个评测证据合同：数据集清单、运行计划、试次记录、运行报告。"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from evalkit.digest import content_digest

# 内容摘要：`sha256:`加 64 个小写十六进制字符，与`evalkit.digest`的输出格式相同；
# 用于条目、配置、计划、报告与制品的身份。
Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
# 全部ID、名称、标签与原因码字段的格式：
# 以ASCII字母或数字开头，其余字符只能是ASCII字母、数字与`._:/@+-`，总长 1～200 个字符。
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")]
# 系统版本、判分器版本与各引用字典的值：1～256 个Unicode字符的文本。
ShortText = Annotated[str, StringConstraints(min_length=1, max_length=256)]
# 引用字典（`source_refs`、`executor_refs`、`system_refs`、步骤`metadata`）的键：
# 小写蛇形标识，以小写字母开头，其余为小写字母、数字或下划线，总长 1～64 个字符。
RefKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
# system_refs中被测系统自报的会话标识：同一会话的全部内容共用（Harnessix为thread_id）。
SESSION_REF = "session_id"
# 用量或成本数值的完整性，由产出试次的适配器声明，evalkit只原样传递，不据此补零或推算：
# `complete`表示数值覆盖试次的全部模型调用；`partial`表示只覆盖已观测到的部分
# （例如Harbor结果里的观测Token）；`unknown`表示没有可信数值。
Completeness = Literal["complete", "partial", "unknown"]
# 运行计划的来源：`preregistered`表示在任何试次开始之前冻结的预注册计划；
# `backfilled`表示事后由已有运行证据推出的计划，不能作为预注册证据引用（ADR 0120 决策4）。
Provenance = Literal["preregistered", "backfilled"]


# 全部evalkit合同的基类，本身不单独序列化。配置含义：`extra="forbid"`拒绝未声明的字段；
# `frozen=True`使实例不可修改，派生新值只能用`model_copy`；`strict=True`关闭类型转换
# （例如不把字符串`"1"`转成整数）；`allow_inf_nan=False`拒绝无穷大与NaN。
class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


# ---------------------------------------------------------------- 数据集清单


class DatasetItem(Contract):
    """一个评测条目的身份；正文由系统侧冻结保存，清单只保留摘要和标签。"""

    # 条目ID，在清单内唯一；Harbor执行方式下等于Harbor任务名。
    item_id: Identifier
    # 条目正文的内容摘要；Harbor执行方式下等于Job锁中该任务的`task.digest`，导入时逐条核对。
    item_digest: Digest
    # 生产者附加的分类标签，例如`repo:django`、`task_kind:<种类>`；最多 32 个，默认没有。
    # evalkit不解释标签，也不把标签导出到Langfuse。
    labels: tuple[Identifier, ...] = Field(default=(), max_length=32)


# 数据集清单：一次评测使用的全部条目的有序列表，嵌入运行计划，随计划一起冻结。
# 条目顺序决定计划槽位的顺序；清单的身份是它的内容摘要`digest`。
class DatasetManifest(Contract):
    # 合同版本，固定为`evalkit.dataset/v1`。
    spec_version: Literal["evalkit.dataset/v1"] = "evalkit.dataset/v1"
    # 数据集名称，例如`harnessix-coding-suite`；evalkit只记录，数据集身份取清单摘要而不是名称。
    name: Identifier
    # 数据集版本，由生产者命名，例如`v1`。
    version: Identifier
    # 全部条目，1～10000 个，`item_id`不得重复。
    items: tuple[DatasetItem, ...] = Field(min_length=1, max_length=10_000)

    @model_validator(mode="after")
    def items_are_unique(self) -> Self:
        """校验条目ID不重复；有重复时以“数据集条目ID重复”拒绝。"""
        if len({item.item_id for item in self.items}) != len(self.items):
            raise ValueError("数据集条目ID重复")
        return self

    @property
    def digest(self) -> str:
        """清单的内容摘要（`sha256:`加 64 个十六进制字符），作为Langfuse数据集身份的输入。"""
        return content_digest(self)


# ---------------------------------------------------------------- 运行计划


class ArmSpec(Contract):
    """一个组别：被测系统、版本与配置摘要，以及产出试次的执行方式。"""

    # 组别ID，在计划内唯一；也是Langfuse实验身份的组成部分。
    arm_id: Identifier
    # 被测系统名称；Harbor执行方式下必须等于Harbor结果中的智能体名称，导入时核对。
    system: Identifier
    # 被测系统版本，例如`0.10.0b48`；导出为Langfuse的`release`，并组成“系统@版本”。
    system_version: ShortText
    # 组别配置的内容摘要，由生产者计算（覆盖哪些配置由生产者决定），evalkit只记录和导出。
    config_digest: Digest
    # 产出试次的执行方式：`harbor`为导入Harbor Job（`evalkit.harbor`）；`http_collect`为
    # 逐条调用服务类系统（`evalkit.collect`，尚未实现）；`import`为导入在别处产生的证据，
    # 例如Suite报告回填。
    executor: Literal["harbor", "http_collect", "import"]


class GraderSpec(Contract):
    """判分器身份；每个判分器至少产出一个布尔分数作为通过判定。"""

    # 判分器ID，在计划内唯一；分数以它标明来源。
    grader_id: Identifier
    # 判分器版本；汇入判分时运行的判分器身份与版本必须与计划声明完全相同。
    version: ShortText
    # 本判分器表示“通过”的布尔分数名称；主指标按这个分数判定通过或失败。
    pass_score: Identifier = Field(description="该判分器输出的布尔通过分数名称")


class RunPlan(Contract):
    """执行前冻结的计划，之后的报告必须绑定其摘要。

    事后回填的计划（provenance=backfilled）由已有运行证据推出，created_at取源计划时间，
    source_refs记录源证据身份；它不能作为预注册证据引用。

    两版字段相同，只有主指标口径不同：v1要求系统正常结束（系统失败、超时即记失败）；
    v2只看主判分器的通过分数，与SWE-bench榜单同口径，“正常结束且通过”另作稳定性指标。
    """

    # 计划版本，只决定主指标口径（见类文档）；默认v1，已有v1计划的摘要因此保持不变。
    spec_version: Literal["evalkit.run-plan/v1", "evalkit.run-plan/v2"] = "evalkit.run-plan/v1"
    # 运行名称；组成Langfuse实验名称，并作为每个Trace的第一个标签。
    run_name: Identifier
    # 本次运行的数据集清单。
    dataset: DatasetManifest
    # 全部组别，1～16 个，`arm_id`不得重复；顺序决定槽位顺序。
    arms: tuple[ArmSpec, ...] = Field(min_length=1, max_length=16)
    # 每个条目在每个组别中的重复次数，1～16；重复序号从 0 开始。
    attempts_per_item: int = Field(ge=1, le=16)
    # 计划内的全部判分器，1～8 个，`grader_id`不得重复。
    graders: tuple[GraderSpec, ...] = Field(min_length=1, max_length=8)
    # 主指标判分器的ID，必须是`graders`之一。
    primary_grader: Identifier
    # 导出到Langfuse的内容级别：`metadata`（默认）只导出元数据，步骤的输入输出正文被去掉；
    # `full`导出步骤正文（提示词、工具输出、模型回复），只用于公开基准（ADR 0120 决策8）。
    content_policy: Literal["metadata", "full"] = "metadata"
    # 计划来源，默认预注册；预注册计划在报告校验时要求冻结时间早于全部试次。
    provenance: Provenance = "preregistered"
    # 回填计划用它记录源证据身份，例如Suite报告摘要；最多 16 项，默认为空。
    source_refs: dict[RefKey, ShortText] = Field(default_factory=dict, max_length=16)
    # 计划冻结时间（带时区）；回填计划取源计划的时间。
    created_at: AwareDatetime

    @model_validator(mode="after")
    def references_resolve(self) -> Self:
        """校验组别与判分器的ID各自不重复，且主指标判分器在计划内。

        拒绝时的错误消息依次为“组别ID重复”“判分器ID重复”“主指标判分器不在计划内”。
        """
        if len({arm.arm_id for arm in self.arms}) != len(self.arms):
            raise ValueError("组别ID重复")
        grader_ids = [grader.grader_id for grader in self.graders]
        if len(set(grader_ids)) != len(grader_ids):
            raise ValueError("判分器ID重复")
        if self.primary_grader not in grader_ids:
            raise ValueError("主指标判分器不在计划内")
        return self

    @property
    def digest(self) -> str:
        """计划的内容摘要（`sha256:`加 64 个十六进制字符）；试次文件与报告以它绑定本计划。"""
        return content_digest(self)

    @property
    def primary_requires_normal_end(self) -> bool:
        """主指标是否要求系统正常结束：v1计划为真，v2计划为假。"""
        return self.spec_version == "evalkit.run-plan/v1"

    def slots(self) -> tuple[tuple[str, str, int], ...]:
        """计划的完整分母：组别 × 条目 × 重复，顺序固定。

        Returns:
            每个槽位一个`(arm_id, item_id, attempt)`三元组，按组别、条目、重复序号的
            嵌套顺序排列；三元组在结果中的下标就是该槽位的`slot`编号。总数等于
            组别数 × 条目数 × `attempts_per_item`。
        """
        return tuple(
            (arm.arm_id, item.item_id, attempt)
            for arm in self.arms
            for item in self.dataset.items
            for attempt in range(self.attempts_per_item)
        )


# ---------------------------------------------------------------- 试次记录


# 判分器为一个试次给出的一个分数；同一试次内（`grader_id`, `name`）不得重复。
class Score(Contract):
    # 分数名称，例如通过分数`task_passed`、原始奖励`reward`。
    name: Identifier
    # 分数值：布尔为通过判定；数值为连续分数（导出为Langfuse数值评分）；
    # 字符串为类别分数（导出为Langfuse类别评分）。
    value: bool | float | str
    # 给出该分数的判分器ID；写入报告时必须是计划声明的判分器。
    grader_id: Identifier


# 一个试次或一个模型调用步骤的模型用量。各项为`None`表示提供方没有给出该项数值，
# 不当作 0；各项数值的单位都是被测系统转交的Provider报告的Token数（`model_calls`除外），
# evalkit不估算、不换算。
class Usage(Contract):
    # 本组数值的完整性，默认`unknown`。
    completeness: Completeness = "unknown"
    # 模型调用次数，不小于 0。
    model_calls: int | None = Field(default=None, ge=0)
    # 输入Token数，不小于 0。
    input_tokens: int | None = Field(default=None, ge=0)
    # 输入中命中缓存的Token数，不小于 0。
    cached_input_tokens: int | None = Field(default=None, ge=0)
    # 输出Token数，不小于 0。
    output_tokens: int | None = Field(default=None, ge=0)
    # 输出中用于推理的Token数，不小于 0。
    reasoning_tokens: int | None = Field(default=None, ge=0)


class Cost(Contract):
    """原币种成本；未知就是未知，不补零、不换算。"""

    # 成本完整性，默认`unknown`；为`unknown`时不能携带金额。
    completeness: Completeness = "unknown"
    # 币种；与`amount`同时为`None`或同时有值。
    # 与harnessix同序：typing的Union缓存把顺序不同但相等的Literal视为同一键，
    # 顺序不一致会让同进程内后生成的JSON Schema枚举顺序漂移。
    currency: Literal["USD", "CNY"] | None = None
    # 金额的十进制字符串：整数部分为`0`或不以 0 开头的 1～15 位数字，可带 1～18 位小数；
    # 不用浮点数，避免舍入改变原始金额。
    amount: (
        Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,14})(\.[0-9]{1,18})?$")] | None
    ) = None

    @model_validator(mode="after")
    def amount_has_currency(self) -> Self:
        """校验金额与币种同时存在，且未知成本不带金额。

        拒绝时的错误消息依次为“成本金额与币种必须同时存在”“未知成本不能携带金额”。
        """
        if (self.amount is None) != (self.currency is None):
            raise ValueError("成本金额与币种必须同时存在")
        if self.completeness == "unknown" and self.amount is not None:
            raise ValueError("未知成本不能携带金额")
        return self


class ArtifactRef(Contract):
    """冻结制品（补丁、原始响应、日志）的身份；路径相对于证据库根目录。"""

    # 制品名称，例如`harbor_result`、`patch`；判分器按名称查找制品。
    name: Identifier
    # 登记时制品完整内容的摘要；读取时内容摘要不同即拒绝。
    digest: Digest
    # 相对于证据库根目录的POSIX路径：不以`/`开头，不含NUL字符，1～512 个字符。
    path: Annotated[str, StringConstraints(pattern=r"^[^/\x00][^\x00]{0,511}$")]


# 试次的执行状态，由执行方式写入：`completed`表示被测系统正常结束；`system_error`表示被测系统
# 自身失败，例如智能体异常退出或自报失败；`timeout`表示被测系统超过执行时限；`infra_error`
# 表示基础设施失败，责任不在被测系统；`missing`表示计划槽位没有任何结果。
# 后两种在主指标中一律记为`invalid`。
TrialStatus = Literal["completed", "system_error", "timeout", "infra_error", "missing"]


class TrialRecord(Contract):
    """计划中的一个槽位；缺失或基础设施失败也占位，保证分母完整。"""

    # 槽位编号，即该槽位在`RunPlan.slots()`中的下标，从 0 开始。
    slot: int = Field(ge=0)
    # 所属组别ID。
    arm_id: Identifier
    # 对应的数据集条目ID。
    item_id: Identifier
    # 重复序号，从 0 开始，小于计划的`attempts_per_item`。
    attempt: int = Field(ge=0)
    # 执行状态，取值见`TrialStatus`。
    status: TrialStatus
    # 状态的固定原因码，例如`completed`、`deadline_exceeded`、`missing_result`。
    reason: Identifier
    # 全部判分器的分数，最多 64 个；`status`为`missing`时必须为空。
    scores: tuple[Score, ...] = Field(default=(), max_length=64)
    # 模型用量，默认全部未知。
    usage: Usage = Usage()
    # 成本，默认未知。
    cost: Cost = Cost()
    # 试次开始时间（带时区）；`None`表示执行方式没有记录。
    started_at: AwareDatetime | None = None
    # 试次结束时间（带时区）；`None`表示执行方式没有记录。两者都有时结束不得早于开始。
    completed_at: AwareDatetime | None = None
    # 冻结制品，最多 64 个；`status`为`missing`时必须为空。
    artifacts: tuple[ArtifactRef, ...] = Field(default=(), max_length=64)
    # 执行方式分配的引用，最多 16 项，例如`harbor_job_id`、`harbor_trial_id`、`agent_os`。
    executor_refs: dict[RefKey, ShortText] = Field(default_factory=dict, max_length=16)
    # 被测系统自报的引用，最多 32 项，例如`thread_id`、`turn_id`、`session_id`。
    system_refs: dict[RefKey, ShortText] = Field(default_factory=dict, max_length=32)

    @model_validator(mode="after")
    def evidence_is_consistent(self) -> Self:
        """校验分数不重复、时间不倒置、缺失试次不带证据。

        拒绝时的错误消息依次为“同一判分器的同名分数重复”“试次时间倒置”
        “缺失试次不能携带分数或制品”。
        """
        if len({(s.grader_id, s.name) for s in self.scores}) != len(self.scores):
            raise ValueError("同一判分器的同名分数重复")
        if self.started_at and self.completed_at and self.completed_at < self.started_at:
            raise ValueError("试次时间倒置")
        if self.status == "missing" and (self.scores or self.artifacts):
            raise ValueError("缺失试次不能携带分数或制品")
        return self

    def score(self, grader_id: str, name: str) -> Score | None:
        """查找指定判分器给出的指定名称的分数。

        Args:
            grader_id: 判分器ID。
            name: 分数名称，例如判分器的`pass_score`。

        Returns:
            匹配的分数；该判分器没有给出这个分数时返回`None`。
        """
        return next((s for s in self.scores if s.grader_id == grader_id and s.name == name), None)


class ArmTrials(Contract):
    """一种执行方式为一个组别产出的全部槽位；判分汇入前落盘的中间证据。"""

    # 合同版本，固定为`evalkit.arm-trials/v1`。
    spec_version: Literal["evalkit.arm-trials/v1"] = "evalkit.arm-trials/v1"
    # 所属计划的摘要；汇入判分时必须等于计划的`digest`。
    plan_digest: Digest
    # 所属组别ID。
    arm_id: Identifier
    # 该组别的全部试次，1～100000 个，全部属于`arm_id`，按`slot`严格递增排列。
    trials: tuple[TrialRecord, ...] = Field(min_length=1, max_length=100_000)

    @model_validator(mode="after")
    def trials_belong_to_arm(self) -> Self:
        """校验全部试次属于本组别，且槽位不重复并按升序排列。

        拒绝时的错误消息依次为“试次不属于该组别”“槽位重复或未按顺序排列”。
        """
        if any(trial.arm_id != self.arm_id for trial in self.trials):
            raise ValueError("试次不属于该组别")
        slots = [trial.slot for trial in self.trials]
        if slots != sorted(set(slots)):
            raise ValueError("槽位重复或未按顺序排列")
        return self


# ---------------------------------------------------------------- 运行报告

# 一个试次在某一口径下的判定：`passed`通过；`failed`失败；`invalid`无效（基础设施失败、
# 缺失，或正常结束却没有布尔通过判定），无效试次仍计入分母。
Outcome = Literal["passed", "failed", "invalid"]


def trial_outcome(
    trial: TrialRecord, grader: GraderSpec, *, require_normal_end: bool = True
) -> Outcome:
    """按判分器的布尔通过分数判定；基础设施失败或缺失为invalid。

    系统失败或超时的试次：require_normal_end时一律记失败；否则判分通过仍记通过，
    没有通过判定（如无补丁未判分）记失败而不是invalid，失败的责任在被测系统。

    流程：
    1. `status`为`infra_error`或`missing`时返回`invalid`；
    2. 取`grader`的通过分数，值恰好为布尔真才算判分通过；
    3. `status`为`system_error`或`timeout`时，只有判分通过且`require_normal_end`为假
       才返回`passed`，否则返回`failed`；
    4. 其余（`completed`）试次：没有通过分数或分数不是布尔值时返回`invalid`，
       否则按分数返回`passed`或`failed`。

    Args:
        trial: 要判定的试次。
        grader: 提供通过分数的判分器；`summarize`与Langfuse投影都传入计划的主指标判分器。
        require_normal_end: 为真时系统失败或超时的试次一律记失败（v1主指标与稳定性指标）；
            为假时只看判分结果（v2主指标）。

    Returns:
        `passed`、`failed`或`invalid`，条件见流程。
    """
    if trial.status in ("infra_error", "missing"):
        return "invalid"
    score = trial.score(grader.grader_id, grader.pass_score)
    passed = score is not None and score.value is True
    if trial.status in ("system_error", "timeout"):
        return "passed" if passed and not require_normal_end else "failed"
    if score is None or not isinstance(score.value, bool):
        return "invalid"
    return "passed" if passed else "failed"


# 一个组别的主指标汇总，由`summarize`从全部试次重算。
class ArmSummary(Contract):
    # 本条汇总所属的组别ID。
    arm_id: Identifier
    # 该组别的试次总数（分母），至少为 1；等于`passed`、`failed`、`invalid`之和。
    scheduled: int = Field(ge=1)
    # 判定为通过的试次数。
    passed: int = Field(ge=0)
    # 判定为失败的试次数。
    failed: int = Field(ge=0)
    # 判定为无效的试次数（基础设施失败、缺失或没有判定）。
    invalid: int = Field(ge=0)


class EvalRunReport(Contract):
    """绑定计划摘要的完整报告；汇总可由全部试次重算。"""

    # 合同版本，固定为`evalkit.run-report/v1`。
    spec_version: Literal["evalkit.run-report/v1"] = "evalkit.run-report/v1"
    # 报告所依据的完整计划。
    plan: RunPlan
    # 计划摘要，必须等于`plan.digest`。
    plan_digest: Digest
    # 全部槽位的试次，按槽位顺序完整覆盖计划，1～100000 个。
    trials: tuple[TrialRecord, ...] = Field(min_length=1, max_length=100_000)
    # 按计划组别顺序排列的主指标汇总，必须等于`summarize(plan, trials)`的结果。
    summary: tuple[ArmSummary, ...]
    # 报告完成时间（带时区）；命令行`report`取生成报告时的当前时间，Suite回填取源报告的完成时间。
    completed_at: AwareDatetime

    @model_validator(mode="after")
    def report_is_recomputable(self) -> Self:
        """校验报告绑定计划、分母完整、分数来源合法、汇总可重算与预注册时间顺序。

        流程（任一步不满足即以括号内的消息拒绝）：
        1. `plan_digest`等于计划摘要（“报告未绑定当前计划”）；
        2. 试次的（组别、条目、重复）序列与`plan.slots()`完全相同，且`slot`依次为
           0、1、2……（“试次必须按计划顺序完整覆盖全部槽位”）；
        3. 每个分数的判分器都在计划内（“分数来自计划外的判分器”）；
        4. `summary`等于按计划口径重算的结果（“汇总与全部试次不一致”）；
        5. 预注册计划还要满足`_require_preregistered_timing`的时间顺序。
        """
        if self.plan_digest != self.plan.digest:
            raise ValueError("报告未绑定当前计划")
        expected = self.plan.slots()
        observed = tuple((t.arm_id, t.item_id, t.attempt) for t in self.trials)
        if observed != expected or tuple(t.slot for t in self.trials) != tuple(
            range(len(expected))
        ):
            raise ValueError("试次必须按计划顺序完整覆盖全部槽位")
        graders = {grader.grader_id for grader in self.plan.graders}
        if any(score.grader_id not in graders for t in self.trials for score in t.scores):
            raise ValueError("分数来自计划外的判分器")
        if self.summary != summarize(self.plan, self.trials):
            raise ValueError("汇总与全部试次不一致")
        if self.plan.provenance == "preregistered":
            _require_preregistered_timing(self)
        return self


def _require_preregistered_timing(report: EvalRunReport) -> None:
    """校验预注册计划的冻结时间早于报告结束时间和每个试次的开始时间。

    没有记录开始时间的试次不参与比较。

    Args:
        report: 计划`provenance`为`preregistered`的报告，由报告校验器传入。

    Raises:
        ValueError: 报告结束早于计划冻结时消息为“运行结束早于计划冻结”；任一试次开始早于
            计划冻结时消息为“试次开始早于计划冻结；事后推出的计划须标记为backfilled”。
            在校验器内抛出，由pydantic转换为`ValidationError`。
    """
    created = report.plan.created_at
    if report.completed_at < created:
        raise ValueError("运行结束早于计划冻结")
    if any(t.started_at is not None and t.started_at < created for t in report.trials):
        raise ValueError("试次开始早于计划冻结；事后推出的计划须标记为backfilled")


def summarize(
    plan: RunPlan, trials: tuple[TrialRecord, ...], *, require_normal_end: bool | None = None
) -> tuple[ArmSummary, ...]:
    """按组别汇总主判分器的判定；默认用计划的主指标口径，传True得到稳定性指标。

    流程：
    1. 取计划的主指标判分器（计划校验已保证它存在）；
    2. 确定口径：`require_normal_end`为`None`时取计划的`primary_requires_normal_end`；
    3. 按计划的组别顺序，对属于该组别的每个试次调用`trial_outcome`，统计三类判定的个数。

    Args:
        plan: 运行计划，提供组别顺序、主指标判分器与默认口径。
        trials: 要汇总的试次，不要求排序；不属于计划组别的试次不计入任何组别。
        require_normal_end: 汇总口径；`None`表示按计划版本决定，`True`得到“正常结束且通过”
            的稳定性指标，`False`只看判分结果。

    Returns:
        每个计划组别一条汇总，顺序与`plan.arms`相同。

    Raises:
        pydantic.ValidationError: 某个组别没有任何试次时，`ArmSummary`的`scheduled`不满足
            “至少为 1”而抛出。
    """
    primary = next(g for g in plan.graders if g.grader_id == plan.primary_grader)
    strict = plan.primary_requires_normal_end if require_normal_end is None else require_normal_end
    result = []
    for arm in plan.arms:
        outcomes = [
            trial_outcome(t, primary, require_normal_end=strict)
            for t in trials
            if t.arm_id == arm.arm_id
        ]
        result.append(
            ArmSummary(
                arm_id=arm.arm_id,
                scheduled=len(outcomes),
                passed=outcomes.count("passed"),
                failed=outcomes.count("failed"),
                invalid=outcomes.count("invalid"),
            )
        )
    return tuple(result)
