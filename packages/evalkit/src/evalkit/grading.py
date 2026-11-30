"""判分器接口、分数汇入报告和双判分一致性；不把多个判分器合并成单一数字。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Protocol

from pydantic import Field

from evalkit.contracts import (
    Contract,
    Digest,
    EvalRunReport,
    GraderSpec,
    Identifier,
    RunPlan,
    Score,
    TrialRecord,
    summarize,
)
from evalkit.errors import EvalkitError


class Grader(Protocol):
    """读取试次与冻结制品，输出带本判分器身份的分数；不能判分时返回空元组。

    由判分器提供方实现（例如`evalkit.harbor.HarborRewardGrader`）；命令行`report`以计划中
    声明的`GraderSpec`为唯一参数构造实例，再交给`build_report`。

    Attributes:
        spec: 本判分器的身份与版本，必须与计划中同ID的声明完全相同。
    """

    spec: GraderSpec

    def grade(self, plan: RunPlan, trial: TrialRecord, evidence_root: Path) -> tuple[Score, ...]:
        """为一个试次判分。

        Args:
            plan: 已冻结的运行计划。
            trial: 要判分的试次，`status`不是`missing`；携带汇入前已有的分数。
            evidence_root: 证据库根目录，试次制品的登记路径相对于它。

        Returns:
            本判分器给出的全部分数，每个分数的`grader_id`都必须等于`spec.grader_id`；
            不能判分时返回空元组。
        """
        ...


def build_report(
    plan: RunPlan,
    trials: tuple[TrialRecord, ...],
    graders: tuple[Grader, ...],
    evidence_root: Path,
    completed_at: datetime,
) -> EvalRunReport:
    """对除缺失外的全部试次运行给定判分器，按槽位排序后生成可重算报告。

    判分器必须是计划声明的同一版本；试次已带的分数（如在别处运行的判分器）原样保留。

    流程：
    1. 核对判分器：ID不重复，且每个判分器的`spec`等于计划中同ID的声明，否则抛错；
    2. 按槽位顺序处理试次：`missing`试次不判分；其余试次依次运行全部判分器，
       任一判分器输出了其他判分器ID的分数即抛错；新分数追加在已有分数之后；
    3. 把追加分数后的试次经JSON往返重新校验（`model_copy`不执行校验器），
       同一判分器的同名分数重复时在这里被拒绝；
    4. 以主指标口径重算汇总，生成报告；报告校验器检查分母完整、计划绑定与预注册时间顺序。

    Args:
        plan: 已冻结的运行计划。
        trials: 全部组别的试次，不要求排序；必须恰好覆盖计划的全部槽位。
        graders: 本次要运行的判分器，可以为空（只汇总已带的分数）。
        evidence_root: 证据库根目录，传给每个判分器。
        completed_at: 报告完成时间（带时区）；预注册计划要求它不早于计划冻结时间。

    Returns:
        绑定计划摘要、包含全部试次与汇总的运行报告。

    Raises:
        EvalkitError: 判分器重复或与计划声明不一致时为`grader_not_in_plan`；判分器输出了
            其他判分器的分数时为`grader_identity_invalid`。判分器自身抛出的异常原样传出。
        pydantic.ValidationError: 分数重复、试次没有完整覆盖计划槽位、分数来自计划外判分器，
            或预注册计划晚于试次开始时抛出。
    """
    declared = {grader.grader_id: grader for grader in plan.graders}
    ids = [grader.spec.grader_id for grader in graders]
    if len(set(ids)) != len(ids) or any(declared.get(g.spec.grader_id) != g.spec for g in graders):
        raise EvalkitError("grader_not_in_plan", "判分器重复，或与计划声明的身份和版本不一致")
    graded = []
    for trial in sorted(trials, key=lambda t: t.slot):
        scores = list(trial.scores)
        if trial.status != "missing":
            for grader in graders:
                produced = grader.grade(plan, trial, evidence_root)
                if any(score.grader_id != grader.spec.grader_id for score in produced):
                    raise EvalkitError("grader_identity_invalid", "判分器输出了其他判分器的分数")
                scores.extend(produced)
        # 经JSON往返重建试次，使TrialRecord的校验器检查追加后的分数。
        graded.append(
            TrialRecord.model_validate_json(
                trial.model_copy(update={"scores": tuple(scores)}).model_dump_json()
            )
        )
    ordered = tuple(graded)
    return EvalRunReport(
        plan=plan,
        plan_digest=plan.digest,
        trials=ordered,
        summary=summarize(plan, ordered),
        completed_at=completed_at,
    )


class Disagreement(Contract):
    """一个试次上两个判分器的通过判定；None表示该判分器没有给出布尔判定。"""

    # 试次的槽位编号。
    slot: int = Field(ge=0)
    # 试次所属的组别ID。
    arm_id: Identifier
    # 试次对应的条目ID。
    item_id: Identifier
    # 试次的重复序号，从 0 开始。
    attempt: int = Field(ge=0)
    # （第一个判分器的判定, 第二个判分器的判定），顺序与`ConsistencyReport.graders`相同；
    # 两者不相等，至多一个为`None`。
    values: tuple[bool | None, bool | None]


# 双判分一致性报告：逐试次比较同一运行报告中两个判分器的布尔通过判定，不合并成单一数字。
# 由命令行`consistency`以0600私有文件写出。
class ConsistencyReport(Contract):
    # 所比较的运行报告绑定的计划摘要。
    plan_digest: Digest
    # 参与比较的两个判分器ID，按调用时的（第一个, 第二个）顺序。
    graders: tuple[Identifier, Identifier]
    # 两个判分器都给出布尔判定的试次数。
    compared: int = Field(ge=0, description="两个判分器都给出布尔判定的试次数")
    # 其中两者判定相同的试次数，不大于`compared`。
    agreed: int = Field(ge=0)
    # 判定不同或只有一方给出判定的全部试次，按报告中的槽位顺序列出。
    disagreements: tuple[Disagreement, ...] = Field(
        description="判定不同或只有一方给出判定的全部试次，逐个列出"
    )


def _pass_value(trial: TrialRecord, grader: GraderSpec) -> bool | None:
    """读取判分器在一个试次上的布尔通过判定。

    Args:
        trial: 要读取的试次。
        grader: 判分器声明，提供判分器ID与通过分数名。

    Returns:
        通过分数存在且是布尔值时返回该值；分数不存在或不是布尔值时返回`None`。
    """
    score = trial.score(grader.grader_id, grader.pass_score)
    return score.value if score is not None and isinstance(score.value, bool) else None


def consistency(report: EvalRunReport, first: str, second: str) -> ConsistencyReport:
    """逐试次比较两个判分器的通过判定；双方都没有判定的试次不计入比较。

    流程：
    1. 两个判分器ID必须不同且都在计划内，否则抛错；
    2. 对每个试次取两个判分器的布尔判定：双方都没有判定时跳过；双方都有判定时计入
       `compared`，相同则计入`agreed`；两者不相等（含只有一方有判定）时列入`disagreements`。

    Args:
        report: 已校验的运行报告。
        first: 第一个判分器ID。
        second: 第二个判分器ID，必须与`first`不同。

    Returns:
        一致性报告；`graders`按（`first`, `second`）的顺序记录。

    Raises:
        EvalkitError: 两个ID相同或任一不在计划内时抛出，错误码`grader_not_in_plan`。
    """
    graders = {grader.grader_id: grader for grader in report.plan.graders}
    if first == second or first not in graders or second not in graders:
        raise EvalkitError("grader_not_in_plan", "一致性比较需要计划内的两个不同判分器")
    # compared：双方都有布尔判定的试次数；agreed：其中判定相同的试次数。
    compared = agreed = 0
    disagreements = []
    for trial in report.trials:
        values = (_pass_value(trial, graders[first]), _pass_value(trial, graders[second]))
        if values == (None, None):
            continue
        if None not in values:
            compared += 1
            agreed += values[0] == values[1]
        if values[0] != values[1]:
            disagreements.append(
                Disagreement(
                    slot=trial.slot,
                    arm_id=trial.arm_id,
                    item_id=trial.item_id,
                    attempt=trial.attempt,
                    values=values,
                )
            )
    return ConsistencyReport(
        plan_digest=report.plan_digest,
        graders=(first, second),
        compared=compared,
        agreed=agreed,
        disagreements=tuple(disagreements),
    )
