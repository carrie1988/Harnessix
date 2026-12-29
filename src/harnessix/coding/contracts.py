"""编程 Agent 的声明：一轮对话的输入、限额与结果。"""

from uuid import UUID

from pydantic import BaseModel, Field


class Limits(BaseModel):
    """一轮对话的限额，由用户在开始时给出。

    Attributes:
        max_steps: 模型调用次数上限，子 Agent 的调用也计入。
        max_tokens: 输入与输出令牌的总上限。
        timeout_seconds: 执行时长上限，等待用户审批的时间不计入。
        max_output_chars: 单个工具结果记录到对话中的字符上限。
        max_tool_calls_per_step: 模型一次最多给出的工具调用数。
    """

    max_steps: int = Field(default=100, ge=1, le=1000)
    max_tokens: int = Field(default=3_000_000, ge=1)
    timeout_seconds: float = Field(default=3600, gt=0, le=86400)
    max_output_chars: int = Field(default=65_536, ge=1, le=1_000_000)
    max_tool_calls_per_step: int = Field(default=32, ge=1, le=128)


class Task(BaseModel):
    """交给编程 Agent 的一轮对话。

    Attributes:
        thread_id: 所属会话。
        turn_id: 本轮的编号，本轮产生的记录编号都由它推导，重新执行时保持不变。
        prompt: 用户的要求。
        limits: 本轮限额。
        continues: 接着哪个任务的上下文继续；会话的第一轮为 None。
        after_cancellation: 接着的任务被用户取消了，而这一轮不是重试它。
    """

    thread_id: UUID
    turn_id: UUID
    prompt: str
    limits: Limits = Limits()
    continues: UUID | None = None
    after_cancellation: bool = False


class Report(BaseModel):
    """一轮对话的结果。过程中的消息、工具调用与用量已经写入任务事件。

    Attributes:
        reply: 模型最后的回复。
    """

    reply: str
