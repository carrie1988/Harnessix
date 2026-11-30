"""按上一次模型响应的真实输入Token校准压缩点与输入上限（ADR 0132）。

压缩点、目标与输入上限都以估算器口径（UTF-8字节）表示，声明模型窗口时按固定的每Token 3字节换算。
真实比例随内容与线上格式变化（Multilingual正式评测实测3.7～6.3），固定比例使“窗口一半”在真实
窗口的30%左右就触发。这里用最近一次已完成主请求的事实校准：该步Context检查记录的估算字节数，
与Provider为同一请求报告的真实输入Token数。

- 只读已持久化的事实（模型尝试与Context检查），同一Session重算结果相同；
- 没有声明窗口、没有Context Planner或还没有完整用量时返回原配置，行为不变；
- 校准只放宽：触发点、目标与输入上限都不低于固定比例换算出的数值；
- 输入上限不超过CompactionTokenWindow.max_input_bytes（出站请求容量），触发点另在输入上限之下
  留出一次退避的余量，所以请求大小始终受出站请求容量约束；退避本身也不越过同一位置。

非职责：不决定是否压缩（见model_history_runtime），不修改压缩计划、摘要来源或其校验。
"""

from __future__ import annotations

from dataclasses import dataclass

from harnessix.context.compaction_runtime_contracts import (
    CompactionRuntimeConfig,
    CompactionTokenWindow,
)
from harnessix.thread.models import Thread

# 主动压缩被跳过（规划不成立或摘要被截断）后，历史再增长四分之一才重试。校准后的触发点留出同样的
# 余量：重试发生时请求仍在输入上限之内，一次失败的压缩不会让Turn因超出输入上限而终止。
SKIPPED_COMPACTION_GROWTH = (5, 4)


@dataclass(frozen=True, slots=True)
class InputObservation:
    """最近一次已完成主请求：估算器口径的输入总量、其中的历史部分，以及真实输入Token。"""

    estimated_input_bytes: int
    history_bytes: int
    input_tokens: int

    @property
    def fixed_bytes(self) -> int:
        """工具定义与指令：每个请求都带、不随历史压缩变化的部分。"""
        return self.estimated_input_bytes - self.history_bytes

    def input_limit(self, window: CompactionTokenWindow) -> int:
        """窗口扣除输出预留与封装开销后的输入上限，按观测比例换算，封顶于出站请求容量。"""
        return min(self._bytes(window.input_limit_tokens), window.max_input_bytes)

    def history_share(self, window: CompactionTokenWindow, divisor: int) -> int:
        """整个请求的真实输入占窗口1/divisor时的历史字节数（已扣除工具定义与指令）。"""
        return self._bytes(window.window_tokens) // divisor - self.fixed_bytes

    def _bytes(self, tokens: int) -> int:
        """把真实Token数按观测到的“估算字节/真实Token”比例换算成估算器口径的字节数。"""
        return tokens * self.estimated_input_bytes // self.input_tokens


def observed_input(thread: Thread) -> InputObservation | None:
    """Thread内最近一次带完整用量的已完成主请求；跨Turn查找，新Turn的首个请求也能校准。"""
    for turn in reversed(thread.turns):
        inspections = {record.model_step: record for record in turn.context_inspections}
        for attempt in reversed(turn.model_attempts):
            inspection = inspections.get(attempt.step)
            if attempt.status == "completed" and attempt.usage.input_tokens and inspection:
                return InputObservation(
                    estimated_input_bytes=inspection.estimated_input_tokens,
                    history_bytes=inspection.history_tokens,
                    input_tokens=attempt.usage.input_tokens,
                )
    return None


def calibrated_compaction(
    config: CompactionRuntimeConfig, window: CompactionTokenWindow | None, thread: Thread
) -> CompactionRuntimeConfig:
    """按真实用量校准压缩配置：触发点与目标改为真实窗口的同一比例，其余字段不变。

    校准只放宽：每个数值都不低于原配置。触发点另有上限（见`_trigger_ceiling`），出站请求容量
    先于真实窗口的一半到达时，触发点停在容量允许的位置。

    Args:
        config: 按固定比例（每Token 3字节）换算的原压缩配置。
        window: 声明的模型窗口；没有声明时不校准。
        thread: 从中读取最近一次已完成主请求的真实输入Token。

    Returns:
        校准后的配置；没有窗口或还没有可用的观测时原样返回`config`。
    """
    observation = _observation(window, thread)
    if window is None or observation is None:
        return config
    policy = config.policy

    # 触发点：真实输入占窗口1/trigger_divisor时的历史大小，不超过“再增长四分之一仍放得下”的上限。
    trigger_for_window = observation.history_share(window, window.trigger_divisor)
    trigger_cap = _trigger_ceiling(observation, window)
    trigger = max(config.trigger_history_tokens, min(trigger_for_window, trigger_cap))

    # 目标：真实输入占窗口1/target_divisor时的历史大小。触发点被上限压低时，目标按原有的
    # 触发点:目标比例一起压低，两者的间隔不变，压缩不会因为间隔变短而每几步就发生一次。
    target_for_window = observation.history_share(window, window.target_divisor)
    target_at_trigger_ratio = trigger * window.trigger_divisor // window.target_divisor
    target = max(policy.target_history_tokens, min(target_for_window, target_at_trigger_ratio))

    # 摘要请求的来源历史最多可以用满整个输入上限。
    summary_input = max(policy.max_summary_input_tokens, observation.input_limit(window))

    calibrated_policy = policy.model_copy(
        update={"target_history_tokens": target, "max_summary_input_tokens": summary_input}
    )
    return config.model_copy(
        update={"trigger_history_tokens": trigger, "policy": calibrated_policy}
    )


def calibrated_limit(window: CompactionTokenWindow | None, thread: Thread) -> int | None:
    """按真实用量校准的输入上限（估算器口径）；没有窗口或观测时为None，沿用Planner固定上限。"""
    observation = _observation(window, thread)
    if window is None or observation is None:
        return None
    return observation.input_limit(window)


def backoff_ceiling(window: CompactionTokenWindow | None, thread: Thread) -> int | None:
    """跳过压缩后的退避只在这个历史字节数以下生效；没有窗口或观测时为None，退避不设上限。

    取值与触发点的上限相同：历史再增长四分之一仍在输入上限之内。跳过发生的位置可能远高于
    触发点（一个大工具结果把历史一步推过触发点），比例变化也会让输入上限变小；历史越过这里
    还不重试，下一个请求就可能放不下。
    """
    observation = _observation(window, thread)
    if window is None or observation is None:
        return None
    return _trigger_ceiling(observation, window)


def relaxed_target_limit(config: CompactionRuntimeConfig) -> int:
    """近期完整组超过压缩目标时，目标最多放宽到目标与触发点的中点。

    放宽只用于让压缩成立；压缩后的历史仍至少比触发点低一半间隔，不会每一步都再压缩。
    """
    return (config.policy.target_history_tokens + config.trigger_history_tokens) // 2


def _observation(window: CompactionTokenWindow | None, thread: Thread) -> InputObservation | None:
    """有声明窗口时取最近一次观测；没有窗口时不必读Thread，直接返回None。"""
    return observed_input(thread) if window is not None else None


def _trigger_ceiling(observation: InputObservation, window: CompactionTokenWindow) -> int:
    """触发点的上限：输入上限扣除工具定义与指令后的五分之四。

    主动压缩被跳过后要等历史再增长四分之一才重试（`SKIPPED_COMPACTION_GROWTH`）。触发点停在
    这个位置，重试时历史增长后的请求仍不超过输入上限。
    """
    grown, base = SKIPPED_COMPACTION_GROWTH
    history_room = observation.input_limit(window) - observation.fixed_bytes
    return history_room * base // grown
