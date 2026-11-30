"""把运行报告投影为实验轨迹与评分；只选择合同字段，不输出提示词、补丁或错误正文。"""

from __future__ import annotations

import json
from datetime import datetime

from pydantic import JsonValue

from evalkit.contracts import (
    SESSION_REF,
    ArmSpec,
    DatasetItem,
    EvalRunReport,
    Outcome,
    RunPlan,
    TrialRecord,
)
from evalkit.contracts import trial_outcome as _trial_outcome
from evalkit.digest import content_digest
from evalkit.harbor import AGENT_ARCH_REF, AGENT_OS_REF, TRIAL_REF
from evalkit.langfuse.contracts import LangfuseExport
from evalkit.langfuse.wire import Attributes, attributes, identifier, score_events, span
from evalkit.steps import StepTrace

# Langfuse的OTel属性前缀：以它开头的Span属性在Langfuse中成为Observation元数据，
# 元数据键是去掉前缀后的部分；读回核验使用同一前缀。
_METADATA = "langfuse.observation.metadata."


def _experiment_name(plan: RunPlan, arm: ArmSpec, digest: str) -> str:
    """生成一个组别在Langfuse中的实验名称。

    Args:
        plan: 报告的运行计划。
        arm: 实验对应的组别。
        digest: 运行报告的内容摘要（`sha256:`加 64 个十六进制字符）。

    Returns:
        “运行名称/组别ID/报告摘要前 12 个十六进制字符”；回填计划在最前面加`backfilled/`，
        使事后推出的运行在界面上与预注册运行区分开。
    """
    prefix = "backfilled/" if plan.provenance == "backfilled" else ""
    return f"{prefix}{plan.run_name}/{arm.arm_id}/{digest.removeprefix('sha256:')[:12]}"


def _trace_attributes(
    plan: RunPlan, arm: ArmSpec, item: DatasetItem, trial: TrialRecord, outcome: Outcome
) -> Attributes:
    """会话、名称与标签写在试次的每个Observation上：Langfuse v4按Observation存储这些字段，
    分批发送时根与步骤也可能不在同一请求。

    sessionId标识一次会话：被测系统自报的会话标识优先，没有会话概念的系统以执行器的一次试次为一个会话；
    没有执行的试次不设。名称为“系统@版本/题目/第几次”（从1数起）。userId为“系统@版本 · 智能体实际
    运行的系统 · 架构”，执行器没有记录运行环境时不设。

    Args:
        plan: 报告的运行计划，提供运行名称。
        arm: 试次所属组别，提供系统名称与版本。
        item: 试次对应的数据集条目。
        trial: 试次记录，提供重复序号、会话标识与运行环境引用。
        outcome: 按计划主指标口径得到的试次判定。

    Returns:
        Trace名称与标签，以及取得到时的`langfuse.session.id`与`langfuse.user.id`。
        标签依次为运行名称、“系统@版本”、条目ID与判定结果，编码为JSON数组字符串。
    """
    system = f"{arm.system}@{arm.system_version}"
    values: Attributes = {
        "langfuse.trace.name": f"{system}/{item.item_id}/attempt{trial.attempt + 1}",
        "langfuse.trace.tags": json.dumps([plan.run_name, system, item.item_id, outcome]),
    }
    session = trial.system_refs.get(SESSION_REF) or trial.executor_refs.get(TRIAL_REF)
    if session is not None:
        values["langfuse.session.id"] = session
    os_name, arch = trial.executor_refs.get(AGENT_OS_REF), trial.executor_refs.get(AGENT_ARCH_REF)
    if os_name is not None and arch is not None:
        values["langfuse.user.id"] = f"{system} · {os_name} · {arch}"
    return values


def _experiment_attributes(
    report: EvalRunReport,
    digest: str,
    arm: ArmSpec,
    item: DatasetItem,
    trial: TrialRecord,
    outcome: Outcome,
    span_id: str,
) -> Attributes:
    """生成试次根Observation的实验属性，使Langfuse把它识别为实验中的一个条目。

    身份规则：实验ID由报告摘要与组别ID派生，报告改变（例如补充判分）即产生新实验；
    数据集ID只由数据集清单摘要派生；条目ID由清单摘要、条目ID、条目摘要与重复序号派生，
    不含组别与报告，因此同一条目的同一重复在各组别、各报告间共享条目ID，可以直接对照。

    Args:
        report: 被投影的运行报告。
        digest: 运行报告的内容摘要。
        arm: 试次所属组别。
        item: 试次对应的数据集条目。
        trial: 试次记录。
        outcome: 按计划主指标口径得到的试次判定。
        span_id: 试次根Span的ID，同时作为实验条目的根Observation ID。

    Returns:
        Observation类型（`agent`）、环境（`evaluation`）、版本（组别的系统版本）、实验与
        数据集身份、实验名称、条目身份，以及输入`{"item_id", "attempt"}`与输出`{"outcome"}`
        的JSON字符串。
    """
    dataset = report.plan.dataset.digest
    return {
        "langfuse.observation.type": "agent",
        "langfuse.environment": "evaluation",
        "langfuse.release": arm.system_version,
        "langfuse.experiment.id": identifier("evalkit.experiment/v1", digest, arm.arm_id),
        "langfuse.experiment.name": _experiment_name(report.plan, arm, digest),
        "langfuse.experiment.dataset.id": identifier("evalkit.dataset/v1", dataset),
        "langfuse.experiment.item.id": identifier(
            "evalkit.item/v1", dataset, item.item_id, item.item_digest, str(trial.attempt)
        ),
        "langfuse.experiment.item.root_observation_id": span_id,
        "langfuse.observation.input": json.dumps(
            {"item_id": item.item_id, "attempt": trial.attempt}
        ),
        "langfuse.observation.output": json.dumps({"outcome": outcome}),
    }


def _metadata(
    report: EvalRunReport,
    digest: str,
    arm: ArmSpec,
    item: DatasetItem,
    trial: TrialRecord,
    outcome: Outcome,
) -> Attributes:
    """生成试次根Observation的白名单元数据。

    只取合同中的结构化字段：计划与组别的身份、条目身份、槽位与重复序号、状态与原因、判定、
    时间来源、用量与原币种成本（未知值保持缺失，不补零），以及全部执行引用（`ref_executor_`
    前缀）与系统引用（`ref_system_`前缀）。不包含提示词、补丁或异常正文。

    Args:
        report: 被投影的运行报告；其汇总中必须有`arm`的条目（报告校验已保证）。
        digest: 运行报告的内容摘要。
        arm: 试次所属组别。
        item: 试次对应的数据集条目。
        trial: 试次记录。
        outcome: 按计划主指标口径得到的试次判定。

    Returns:
        以`langfuse.observation.metadata.`为前缀的属性；值为`None`的字段不出现。
        `time_source`为`trial`表示窗口取自试次起止时间，为`report_window`表示试次缺少时间、
        窗口取自报告（见`_window`）。
    """
    plan = report.plan
    scheduled = next(s.scheduled for s in report.summary if s.arm_id == arm.arm_id)
    evidence: dict[str, str | int | bool | None] = {
        "run_name": plan.run_name,
        "plan_digest": report.plan_digest,
        "source_report_digest": digest,
        "provenance": plan.provenance,
        "content_policy": plan.content_policy,
        "primary_grader": plan.primary_grader,
        "arm_id": arm.arm_id,
        "system": arm.system,
        "system_version": arm.system_version,
        "config_digest": arm.config_digest,
        "executor": arm.executor,
        "scheduled_trials": scheduled,
        "item_id": item.item_id,
        "item_digest": item.item_digest,
        "attempt": trial.attempt,
        "slot": trial.slot,
        "status": trial.status,
        "reason": trial.reason,
        "outcome": outcome,
        "time_source": "trial" if trial.started_at and trial.completed_at else "report_window",
        "usage_completeness": trial.usage.completeness,
        "usage_model_calls": trial.usage.model_calls,
        "usage_input_tokens": trial.usage.input_tokens,
        "usage_cached_input_tokens": trial.usage.cached_input_tokens,
        "usage_output_tokens": trial.usage.output_tokens,
        "usage_reasoning_tokens": trial.usage.reasoning_tokens,
        "cost_completeness": trial.cost.completeness,
        "cost_currency": trial.cost.currency,
        "cost_amount": trial.cost.amount,
    }
    evidence.update({f"ref_executor_{k}": v for k, v in sorted(trial.executor_refs.items())})
    evidence.update({f"ref_system_{k}": v for k, v in sorted(trial.system_refs.items())})
    return {_METADATA + key: value for key, value in evidence.items() if value is not None}


def _score_values(
    trial: TrialRecord, outcome: Outcome, normal_end_outcome: Outcome | None
) -> dict[str, float | str]:
    """normal_end_outcome只在主指标不要求正常结束的计划（v2）中给出，即稳定性指标。

    Args:
        trial: 试次记录，提供起止时间与全部分数。
        outcome: 按计划主指标口径得到的试次判定。
        normal_end_outcome: 要求正常结束的稳定性判定；v1计划传`None`，此时不输出该评分。

    Returns:
        评分名称 → 值：`outcome`（类别）；v2计划另有`normal_end_outcome`（类别）；试次有
        起止时间时有`elapsed_seconds`（数值，单位秒）；每个分数以“判分器ID/分数名”为名，
        字符串分数保持字符串，布尔与数值分数转为浮点数（真为 1.0，假为 0.0）。
    """
    values: dict[str, float | str] = {"outcome": outcome}
    if normal_end_outcome is not None:
        values["normal_end_outcome"] = normal_end_outcome
    if trial.started_at is not None and trial.completed_at is not None:
        values["elapsed_seconds"] = (trial.completed_at - trial.started_at).total_seconds()
    for score in trial.scores:
        name = f"{score.grader_id}/{score.name}"
        values[name] = score.value if isinstance(score.value, str) else float(score.value)
    return values


def _window(report: EvalRunReport, trial: TrialRecord) -> tuple[datetime, datetime]:
    """缺少试次时间时使用报告窗口，并在元数据中标记time_source。

    取值规则（“最早开始”指报告中全部已记录开始时间的最小值，都没有时取报告完成时间）：
    - 开始：试次有开始时间时用它；否则取最早开始与（试次结束时间，没有时取报告完成时间）
      两者中较早的一个；
    - 结束：试次有结束时间时用它；否则取报告完成时间与开始两者中较晚的一个。
    按这一规则，返回的开始总是不晚于结束。

    Args:
        report: 被投影的运行报告。
        trial: 要确定时间窗口的试次。

    Returns:
        （开始, 结束），都带时区。
    """
    earliest = min(
        (t.started_at for t in report.trials if t.started_at is not None),
        default=report.completed_at,
    )
    start = trial.started_at or min(earliest, trial.completed_at or report.completed_at)
    end = trial.completed_at or max(report.completed_at, start)
    return start, end


def _usage_details(step_usage: object) -> str | None:
    """把步骤用量编码为Langfuse的`usage_details`属性值。

    字段映射：`input_tokens`→`input`，`output_tokens`→`output`，`cached_input_tokens`→
    `input_cached`，`reasoning_tokens`→`output_reasoning`；值为`None`或对象没有该属性的项
    不输出。

    Args:
        step_usage: 步骤的用量对象，按属性名读取（实际为`evalkit.contracts.Usage`）。

    Returns:
        按键排序的JSON对象字符串；四项都没有值时返回`None`。
    """
    fields = {
        "input": getattr(step_usage, "input_tokens", None),
        "output": getattr(step_usage, "output_tokens", None),
        "input_cached": getattr(step_usage, "cached_input_tokens", None),
        "output_reasoning": getattr(step_usage, "reasoning_tokens", None),
    }
    details = {key: value for key, value in fields.items() if value is not None}
    return json.dumps(details, sort_keys=True) if details else None


def _step_spans(
    trace_id: str,
    root_span_id: str,
    trace: StepTrace,
    full_content: bool,
    trace_fields: Attributes,
) -> list[JsonValue]:
    """系统适配器提供的步骤投影为根Observation之下的子Observation；正文只在完整内容级别导出。

    流程：
    1. 内容级别不是完整内容时先去掉全部正文；
    2. 每个步骤的Span ID取`identifier("evalkit.step/v1", Trace ID, 步骤ID)`的前 16 个字符，
       同一报告重发时不变；
    3. 每个步骤写入Observation类型（步骤类别）、环境、步骤ID与状态、`ref_step_`前缀的步骤
       引用，以及存在时的模型名称、用量与输入输出正文，再加上试次共用的会话与名称属性；
    4. 有父步骤的挂在父步骤之下，否则挂在试次根Span之下。

    Args:
        trace_id: 试次的Trace ID。
        root_span_id: 试次根Span的ID。
        trace: 该试次的逐步记录。
        full_content: 计划内容级别为`full`时为真，此时导出步骤正文。
        trace_fields: `_trace_attributes`生成的会话、用户、名称与标签属性，写在每个步骤上。

    Returns:
        按逐步记录顺序排列的步骤Span列表。
    """
    steps = (trace if full_content else trace.without_content()).steps
    ids = {s.step_id: identifier("evalkit.step/v1", trace_id, s.step_id)[:16] for s in steps}
    result: list[JsonValue] = []
    for step in steps:
        values: Attributes = {
            "langfuse.observation.type": step.kind,
            "langfuse.environment": "evaluation",
            _METADATA + "step_id": step.step_id,
            _METADATA + "step_status": step.status,
        }
        values.update({f"{_METADATA}ref_step_{k}": v for k, v in sorted(step.metadata.items())})
        if step.model is not None:
            values["langfuse.observation.model.name"] = step.model
        usage = _usage_details(step.usage) if step.usage is not None else None
        if usage is not None:
            values["langfuse.observation.usage_details"] = usage
        if step.input_text is not None:
            values["langfuse.observation.input"] = step.input_text
        if step.output_text is not None:
            values["langfuse.observation.output"] = step.output_text
        values.update(trace_fields)
        parent = ids[step.parent_step_id] if step.parent_step_id else root_span_id
        result.append(
            span(
                trace_id,
                ids[step.step_id],
                step.name,
                step.started_at,
                step.completed_at,
                step.status == "ok",
                values,
                parent_span_id=parent,
            )
        )
    return result


def _bind_steps(report: EvalRunReport, step_traces: tuple[StepTrace, ...]) -> dict[int, StepTrace]:
    """把逐步记录按槽位关联到报告中的试次。

    Args:
        report: 已重新校验的运行报告。
        step_traces: 系统适配器提供的逐步记录，每个试次至多一份。

    Returns:
        槽位编号 → 逐步记录；没有逐步记录的槽位不出现。

    Raises:
        ValueError: 逐步记录的计划摘要与报告不同或槽位超出范围时，消息为“步骤记录不属于该报告
            的计划槽位”；同一槽位出现两份或指向`missing`试次时，消息为“步骤记录重复或指向缺失
            试次”。
    """
    by_slot: dict[int, StepTrace] = {}
    for trace in step_traces:
        if trace.plan_digest != report.plan_digest or not 0 <= trace.slot < len(report.trials):
            raise ValueError("步骤记录不属于该报告的计划槽位")
        if trace.slot in by_slot or report.trials[trace.slot].status == "missing":
            raise ValueError("步骤记录重复或指向缺失试次")
        by_slot[trace.slot] = trace
    return by_slot


def build_export(report: EvalRunReport, step_traces: tuple[StepTrace, ...] = ()) -> LangfuseExport:
    """重校验报告后投影；全部槽位都生成Trace，缺失和无效试次不会被丢弃。

    流程：
    1. 经JSON往返重新校验报告：绕过校验构造或被`model_copy`改动的报告（例如伪造的汇总）
       在这里被拒绝；
    2. 把逐步记录关联到槽位；
    3. 计算报告摘要，作为全部身份的来源；
    4. 按槽位顺序为每个试次：按计划口径判定（v2计划另算要求正常结束的稳定性判定）；
       Trace ID取`identifier("evalkit.trace/v1", 报告摘要, 槽位)`的前 32 个字符，根Span ID
       取`identifier("evalkit.root/v1", Trace ID)`的前 16 个字符；确定时间窗口；生成根Span
       （判定为`passed`时状态为OK，否则为ERROR）与评分（时间取窗口结束），有逐步记录时
       追加步骤Span；
    5. 组装唯一的`resourceSpans`与全部评分。
    相同的报告与逐步记录多次投影得到相同的结果，重发不会在Langfuse中产生新身份。

    Args:
        report: 要投影的运行报告。
        step_traces: 系统适配器提供的逐步记录，默认没有；每个试次至多一份。

    Returns:
        Langfuse投影，绑定报告摘要与计划摘要。

    Raises:
        pydantic.ValidationError: 报告重新校验失败，或评分总数超过投影合同上限时抛出。
        ValueError: 逐步记录不属于本报告或重复时抛出（见`_bind_steps`）。
    """
    # 1～3. 重新校验报告，关联逐步记录，取报告摘要作为全部身份的来源。
    report = EvalRunReport.model_validate_json(report.model_dump_json())
    steps_by_slot = _bind_steps(report, step_traces)
    digest = content_digest(report)
    plan = report.plan
    primary = next(g for g in plan.graders if g.grader_id == plan.primary_grader)
    arms = {arm.arm_id: arm for arm in plan.arms}
    items = {item.item_id: item for item in plan.dataset.items}
    spans: list[JsonValue] = []
    scores: list[dict[str, JsonValue]] = []
    # 计划主指标是否要求正常结束（v1为真）；为假（v2）时另算稳定性判定。
    strict = plan.primary_requires_normal_end
    # 4. 逐槽位生成根Span、评分与步骤Span。
    for trial in report.trials:
        arm, item = arms[trial.arm_id], items[trial.item_id]
        outcome = _trial_outcome(trial, primary, require_normal_end=strict)
        normal_end_outcome = None if strict else _trial_outcome(trial, primary)
        trace_id = identifier("evalkit.trace/v1", digest, str(trial.slot))[:32]
        span_id = identifier("evalkit.root/v1", trace_id)[:16]
        start, end = _window(report, trial)
        # 会话、用户、名称与标签同时写在根Span与每个步骤Span上。
        trace_fields = _trace_attributes(plan, arm, item, trial, outcome)
        metadata = _experiment_attributes(report, digest, arm, item, trial, outcome, span_id)
        metadata.update(_metadata(report, digest, arm, item, trial, outcome))
        metadata.update(trace_fields)
        spans.append(
            span(trace_id, span_id, "evalkit.trial", start, end, outcome == "passed", metadata)
        )
        values = _score_values(trial, outcome, normal_end_outcome)
        scores.extend(score_events(trace_id, span_id, values, end))
        if trial.slot in steps_by_slot:
            full = plan.content_policy == "full"
            steps = steps_by_slot[trial.slot]
            spans.extend(_step_spans(trace_id, span_id, steps, full, trace_fields))
    # 5. 组装投影：唯一的资源与scope包含全部Span。
    return LangfuseExport(
        source_report_digest=digest,
        plan_digest=report.plan_digest,
        content_policy=plan.content_policy,
        resource_spans=(
            {
                "resource": {"attributes": attributes({"service.name": "evalkit"})},
                "scopeSpans": [{"scope": {"name": "evalkit.langfuse"}, "spans": spans}],
            },
        ),
        scores=tuple(scores),
    )
