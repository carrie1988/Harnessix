"""系统适配器提供的中立逐步记录；evalkit只编码和关联，不解释系统内部状态。"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from evalkit.contracts import Contract, Identifier, RefKey, ShortText, Usage

# 一个步骤正文（`Step.input_text`或`Step.output_text`）的长度上限，单位是Unicode字符数；
# 与`Step`两个正文字段的`max_length`相同，`step_text`截断后的结果保证不超过它。
STEP_TEXT_LIMIT = 1_000_000


def step_text(blocks: Iterable[tuple[str, str]]) -> str | None:
    """各系统共用的步骤正文格式：每段以“[标签]”起头，段间空行；超过上限截断并注明截掉的字符数。

    模型调用的输入只含上次调用之后新增的内容（首次为任务），输出含回复与发出的工具调用，
    两个系统按同一口径拼接，Langfuse中同类步骤可直接对照。

    流程：
    1. 跳过正文为空字符串的段，其余每段写成“[标签]”换行加正文，段与段之间隔一个空行；
    2. 拼接结果为空时返回`None`；
    3. 结果不超过`STEP_TEXT_LIMIT`个字符时原样返回；
    4. 超过时保留开头部分，末尾追加“\\n…[truncated N chars]”，N是截掉的字符数。预留
       标注长度时按拼接全文的长度计算位数，N不会比它多位，因此截断结果不超过上限。

    Args:
        blocks: 按顺序排列的`(标签, 正文)`对，例如`("user", 任务文字)`、
            `("tool_call bash", 命令)`；只遍历一次，可以是生成器。

    Returns:
        拼接（必要时截断）后的正文，长度不超过`STEP_TEXT_LIMIT`个Unicode字符；
        没有任何非空正文时返回`None`。
    """
    text = "\n\n".join(f"[{label}]\n{body}" for label, body in blocks if body)
    if not text:
        return None
    if len(text) <= STEP_TEXT_LIMIT:
        return text
    keep = STEP_TEXT_LIMIT - len(f"\n…[truncated {len(text)} chars]")  # 按位数上界预留标注
    return text[:keep] + f"\n…[truncated {len(text) - keep} chars]"


class Step(Contract):
    """一次模型调用、工具调用或其他步骤；正文只在计划声明完整内容时出现。"""

    # 系统内的稳定事件ID，在一个试次内唯一；Langfuse中步骤的Observation ID由它派生。
    step_id: Identifier = Field(description="系统内的稳定事件ID，重发时保持不变")
    # 父步骤的`step_id`，必须在同一试次内；`None`表示直接挂在试次的根Observation之下。
    parent_step_id: Identifier | None = None
    # 步骤类别：`generation`为一次模型调用；`tool`为一次工具调用；`span`为既不是模型调用
    # 也不是工具调用的其他步骤。导出为Langfuse的Observation类型。
    kind: Literal["generation", "tool", "span"]
    # 步骤名称，例如工具名`read_file`；导出为Observation名称。
    name: ShortText
    # 步骤开始时间（带时区）。
    started_at: AwareDatetime
    # 步骤结束时间（带时区），不得早于`started_at`。
    completed_at: AwareDatetime
    # 步骤结果：`ok`为成功，`error`为失败；导出为Span状态码。
    status: Literal["ok", "error"]
    # 模型名称，只有`generation`步骤可以携带；`None`表示未知。
    model: ShortText | None = None
    # 这一次模型调用的用量，只有`generation`步骤可以携带；`None`表示未知。
    usage: Usage | None = None
    # 步骤输入正文，最多 1000000 个Unicode字符；`None`表示没有正文或导出时已去掉。
    input_text: str | None = Field(default=None, max_length=1_000_000)
    # 步骤输出正文，最多 1000000 个Unicode字符；`None`表示没有正文或导出时已去掉。
    output_text: str | None = Field(default=None, max_length=1_000_000)
    # 系统适配器附加的引用，最多 32 项；导出为Langfuse元数据`ref_step_<键>`。
    metadata: dict[RefKey, ShortText] = Field(default_factory=dict, max_length=32)

    @model_validator(mode="after")
    def window_is_ordered(self) -> Self:
        """校验时间不倒置，且只有模型调用步骤携带模型与用量。

        拒绝时的错误消息依次为“步骤时间倒置”“只有模型调用步骤携带模型与用量”。
        """
        if self.completed_at < self.started_at:
            raise ValueError("步骤时间倒置")
        if self.kind != "generation" and (self.model is not None or self.usage is not None):
            raise ValueError("只有模型调用步骤携带模型与用量")
        return self


class StepTrace(Contract):
    """一个试次的全部步骤，按开始时间排序。"""

    # 所属计划的摘要；导出时必须等于运行报告的`plan_digest`，否则拒绝。
    plan_digest: Identifier
    # 所属试次的槽位编号；导出时必须指向报告中存在且不是`missing`的试次。
    slot: int = Field(ge=0)
    # 全部步骤，最多 20000 个，按`started_at`非降序排列，`step_id`不得重复。
    steps: tuple[Step, ...] = Field(max_length=20_000)

    @model_validator(mode="after")
    def steps_are_consistent(self) -> Self:
        """校验步骤ID唯一、父步骤在同一试次内、步骤按开始时间排序。

        拒绝时的错误消息依次为“步骤ID重复”“父步骤不在同一试次内”“步骤必须按开始时间排序”。
        """
        ids = [step.step_id for step in self.steps]
        if len(set(ids)) != len(ids):
            raise ValueError("步骤ID重复")
        known = set(ids)
        if any(s.parent_step_id is not None and s.parent_step_id not in known for s in self.steps):
            raise ValueError("父步骤不在同一试次内")
        if list(self.steps) != sorted(self.steps, key=lambda s: s.started_at):
            raise ValueError("步骤必须按开始时间排序")
        return self

    def without_content(self) -> StepTrace:
        """元数据级别导出：去掉全部正文。

        Returns:
            新的逐步记录，每个步骤的`input_text`与`output_text`都为`None`，其余字段不变；
            原记录不被修改。
        """
        return self.model_copy(
            update={
                "steps": tuple(
                    s.model_copy(update={"input_text": None, "output_text": None})
                    for s in self.steps
                )
            }
        )
