"""模型请求进行中的生成阶段与用量估算：只用于显示，请求结束后以服务商报回的用量为准。

服务商在请求结束时才报回用量；一次请求可能持续几分钟，其间Token与费用一直不变，界面看起来像卡住。
这里从生成进度流（按类别累计的字节数，见agent/generation_progress.py）估算本次请求已经生成了多少，
并用上一次请求的用量估算本次请求的输入。估算按字节数换算，与实际值有偏差，界面一律标明“约”。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from harnessix.agent.generation_progress import GenerationCounts, latest_counts
from harnessix.product_ui.projection import ProductViewState

# 与上下文预算相同的换算口径：约3个UTF-8字节折合1个Token（中文一字约1个，英文与代码约4个字符1个）。
UTF8_BYTES_PER_TOKEN: Final = 3
# 修改文件的工具：模型正在生成它的参数时，阶段显示为“正在生成修改内容”。
_PATCH_TOOL: Final = "apply_patch_batch"
# 工具调用开始后参数只到了开头这么多字节：服务端在把参数攒到写完才整段发出（ADR 0166），
# 例如vLLM与百炼只先发出`{"files": `。逐段返回参数的服务几秒内就会超过这个数。
HELD_BACK_PREFIX_BYTES: Final = 64
GenerationPhase = Literal["thinking", "editing", "calling", "replying"]
# 失败尝试的类别（agent/generation_progress.py发布的固定词）到界面说明。
_FAILURE_TEXT: Final = {
    "network": "网络中断或超时",
    "rate_limit": "被限流",
    "server": "服务端出错",
}
_PHASE_LABELS: Final[dict[GenerationPhase, str]] = {
    "thinking": "思考中",
    "editing": "正在生成修改内容",
    "calling": "正在生成操作内容",
    "replying": "生成回复中",
}


@dataclass(frozen=True, slots=True)
class InFlightRequest:
    """正在进行的一次模型请求：所处阶段，以及估算的已生成Token数与输入Token数。"""

    phase: GenerationPhase
    output_tokens: int
    input_tokens: int
    # 工具调用已开始、参数只到了开头几个字节：服务端写完参数才会一次返回。
    arguments_held_back: bool = False

    @property
    def phase_label(self) -> str:
        """所处阶段的界面文案，例如“思考中”。"""
        return _PHASE_LABELS[self.phase]

    @property
    def label(self) -> str:
        """运行提示里的文案，例如“正在生成修改内容 · 约 3,400 tokens”；还没有任何输出时只写阶段。"""

        if not self.output_tokens:
            return self.phase_label
        return f"{self.phase_label} · 约 {approximate(self.output_tokens):,} tokens"

    @property
    def total_tokens(self) -> int:
        """这次请求估算的Token数：输入加已生成的输出。"""
        return self.input_tokens + self.output_tokens


def _current_counts(view: ProductViewState | None) -> GenerationCounts | None:
    """正在调用模型的这一步最近一行生成进度；不在调用模型或还没有进度时返回None。"""

    turn = None if view is None else view.current_turn
    if view is None or turn is None or turn.status != "calling_model":
        return None
    for stream in view.streams:
        # model_step是已结算用量的步数；正在调用模型的步骤号更大。
        if (
            stream.progress
            and not stream.compaction
            and stream.turn_id == turn.turn_id
            and stream.model_step > turn.model_step
        ):
            return latest_counts(stream.text)
    return None


def compacting(view: ProductViewState | None) -> bool:
    """当前Turn正在为下一步压缩较早的对话（ADR 0167）：准备上下文期间收到了压缩进度。"""

    turn = None if view is None else view.current_turn
    if view is None or turn is None or turn.status != "preparing_context":
        return False
    return any(
        stream.compaction and stream.turn_id == turn.turn_id and stream.model_step > turn.model_step
        for stream in view.streams
    )


def in_flight_request(view: ProductViewState | None) -> InFlightRequest | None:
    """当前Turn正在调用模型且已有生成内容（或工具调用已开始）时给出估算；否则返回None。"""

    counts = _current_counts(view)
    generated = 0 if counts is None else counts.reasoning + counts.text + counts.arguments
    if view is None or counts is None or not (generated or counts.tool):
        return None
    phase: GenerationPhase = "thinking"
    if counts.arguments or counts.tool:
        phase = "editing" if counts.tool == _PATCH_TOOL else "calling"
    elif counts.text:
        phase = "replying"
    return InFlightRequest(
        phase,
        generated // UTF8_BYTES_PER_TOKEN,
        view.last_request_tokens or 0,
        arguments_held_back=phase in {"editing", "calling"}
        and counts.arguments <= HELD_BACK_PREFIX_BYTES,
    )


@dataclass(frozen=True, slots=True)
class RequestRetry:
    """这一步的请求失败后正在自动重试：第几次尝试，上次失败的类别。"""

    attempt: int
    failure: str | None

    @property
    def text(self) -> str:
        """例如“第 2 次尝试，上次网络中断或超时”。"""

        reason = _FAILURE_TEXT.get(self.failure or "", "请求失败")
        return f"第 {self.attempt} 次尝试，上次{reason}"


def request_retry(view: ProductViewState | None) -> RequestRetry | None:
    """这一步正在重试时返回尝试序号与上次失败的类别（Beta Issue #11）；第一次尝试时返回None。"""

    counts = _current_counts(view)
    if counts is None or counts.attempt < 2:
        return None
    return RequestRetry(counts.attempt, counts.failure)


def approximate(tokens: int) -> int:
    """估算值只保留两到三位有效数字：870、3,400、38,000。"""

    step = 10 if tokens < 1_000 else 100 if tokens < 10_000 else 1_000
    return max(step, round(tokens / step) * step)
