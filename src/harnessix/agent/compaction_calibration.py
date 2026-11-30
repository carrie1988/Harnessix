"""按上一次模型响应的真实输入Token校准压缩点与输入上限（ADR 0132）。

压缩点、目标与输入上限都以估算器口径（UTF-8字节）表示，声明模型窗口时按固定的每Token 3字节换算。
真实比例随内容与线上格式变化（Multilingual正式评测实测3.7～6.3），固定比例使“窗口一半”在真实
窗口的30%左右就触发。这里用最近一次已完成主请求的事实校准：该步Context检查记录的估算字节数，
与Provider为同一请求报告的真实输入Token数。

- 只读已持久化的事实（模型尝试与Context检查），同一Session重算结果相同；
- 没有声明窗口、没有Context Planner，或还没有报告了输入用量的已完成主请求时返回原配置，
  行为不变（只看`input_tokens`是否大于 0，不要求用量的`completeness`为`complete`）；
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

# 主动压缩被跳过（规划不成立、摘要写得太长等，见`model_history_runtime.PROACTIVE_SKIPPABLE`）后，
# 历史再增长四分之一才重试。校准后的触发点留出同样的余量：重试发生时请求仍在输入上限之内，一次失败的
# 压缩不会让Turn因超出输入上限而终止。
# 取值是一个比例`(分子, 分母)` = `(5, 4)`，即“历史达到跳过时的 5/4 倍才重试”；
# `model_history_runtime.compaction_backed_off`与本模块的`_trigger_ceiling_utf8_bytes`共用这一比例。
SKIPPED_COMPACTION_GROWTH = (5, 4)


@dataclass(frozen=True, slots=True)
class InputObservation:
    """最近一次已完成主请求：估算器口径的输入总量、其中的历史部分，以及真实输入Token。

    由`observed_input`从持久事实构造，只在一次校准计算内使用，不保存。三个数字来自同一个模型
    步骤：前两个取自该步骤的Context检查记录，`input_tokens`取自Provider为该步骤报告的用量。
    比例“估算字节/真实Token” = `estimated_input_bytes / input_tokens`，本类的换算都按这个比例。

    Attributes:
        estimated_input_bytes: 该请求的估算输入总量（历史、工具定义与指令之和），单位是 UTF-8
            字节（估算器`utf8-bytes/v1`），取自Context检查记录的`estimated_input_tokens`（该字段
            沿用旧名，存的就是 UTF-8 字节数）。
        history_bytes: 其中模型历史部分的估算大小，单位同上，取自Context检查记录的`history_tokens`。
        input_tokens: Provider为同一请求报告的输入 Token 数；`observed_input`保证它大于 0。
    """

    estimated_input_bytes: int
    history_bytes: int
    input_tokens: int

    @property
    def fixed_bytes(self) -> int:
        """工具定义与指令：每个请求都带、不随历史压缩变化的部分，单位是 UTF-8 字节。"""
        return self.estimated_input_bytes - self.history_bytes

    def input_limit_utf8_bytes(self, window: CompactionTokenWindow) -> int:
        """窗口扣除输出预留与封装开销后的输入上限，按观测比例换算，封顶于出站请求容量。

        公式：输入上限 = min(`window.input_limit_tokens` × 观测比例, `window.max_input_bytes`)。

        Args:
            window: 宿主声明的模型窗口，`input_limit_tokens`是真实 Token 口径的输入上限。

        Returns:
            估算器口径（UTF-8 字节）的输入上限，不超过`window.max_input_bytes`。
        """
        return min(self._tokens_to_utf8_bytes(window.input_limit_tokens), window.max_input_bytes)

    def history_share_utf8_bytes(self, window: CompactionTokenWindow, divisor: int) -> int:
        """整个请求的真实输入占窗口1/divisor时的历史字节数（已扣除工具定义与指令）。

        公式：历史份额 = `window.window_tokens` × 观测比例 ÷ `divisor` − `fixed_bytes`。

        Args:
            window: 宿主声明的模型窗口，`window_tokens`是真实 Token 口径的窗口大小。
            divisor: 窗口的分母，取`window.trigger_divisor`或`window.target_divisor`，大于 0。

        Returns:
            估算器口径（UTF-8 字节）的历史大小；工具定义与指令已超过该份额时结果为负数，
            调用方用`max`与原配置比较，负数不会被采用。
        """
        return self._tokens_to_utf8_bytes(window.window_tokens) // divisor - self.fixed_bytes

    def _tokens_to_utf8_bytes(self, tokens: int) -> int:
        """把真实Token数按观测到的“估算字节/真实Token”比例换算成估算器口径的字节数。

        Args:
            tokens: 真实 Token 数（Provider 口径），不小于 0。

        Returns:
            `tokens × estimated_input_bytes ÷ input_tokens`，向下取整，单位是 UTF-8 字节。
        """
        return tokens * self.estimated_input_bytes // self.input_tokens


def observed_input(thread: Thread) -> InputObservation | None:
    """找出Thread内最近一次报告了输入用量的已完成主请求；跨Turn查找，新Turn的首个请求也能校准。

    流程：从最后一个Turn向前、每个Turn内从最后一次主模型尝试向前，取第一个同时满足以下条件的
    尝试：状态是`completed`；Provider报告的`input_tokens`非空且大于 0；同一模型步骤有Context
    检查记录。只读持久事实，同一Session重算结果相同。摘要请求的尝试不在`model_attempts`里，
    不参与校准。

    Args:
        thread: 当前Thread的投影。

    Returns:
        找到时返回该请求的观测；没有任何满足条件的尝试（例如还没有完成过主请求、未配置Context
        Planner因而没有检查记录）时返回None。
    """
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

    校准只放宽：每个数值都不低于原配置。触发点另有上限（见`_trigger_ceiling_utf8_bytes`），出站请求容量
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
    window_trigger_utf8_bytes = observation.history_share_utf8_bytes(window, window.trigger_divisor)
    trigger_cap_utf8_bytes = _trigger_ceiling_utf8_bytes(observation, window)
    trigger_utf8_bytes = max(
        config.trigger_history_tokens, min(window_trigger_utf8_bytes, trigger_cap_utf8_bytes)
    )

    # 目标：真实输入占窗口1/target_divisor时的历史大小。触发点被上限压低时，目标按原有的
    # 触发点:目标比例一起压低，两者的间隔不变，压缩不会因为间隔变短而每几步就发生一次。
    window_target_utf8_bytes = observation.history_share_utf8_bytes(window, window.target_divisor)
    trigger_ratio_target_utf8_bytes = (
        trigger_utf8_bytes * window.trigger_divisor // window.target_divisor
    )
    target_utf8_bytes = max(
        policy.target_history_tokens, min(window_target_utf8_bytes, trigger_ratio_target_utf8_bytes)
    )

    # 摘要请求的来源历史最多可以用满整个输入上限。
    summary_input_utf8_bytes = max(
        policy.max_summary_input_tokens, observation.input_limit_utf8_bytes(window)
    )

    # 压缩配置中以`_tokens`结尾的字段沿用旧名（持久格式），存的就是上面这些 UTF-8 字节数。
    calibrated_policy = policy.model_copy(
        update={
            "target_history_tokens": target_utf8_bytes,
            "max_summary_input_tokens": summary_input_utf8_bytes,
        }
    )
    return config.model_copy(
        update={"trigger_history_tokens": trigger_utf8_bytes, "policy": calibrated_policy}
    )


def calibrated_limit(window: CompactionTokenWindow | None, thread: Thread) -> int | None:
    """计算按真实用量校准的输入上限（估算器口径），交给Context Planner作为本次请求的输入上限。

    Args:
        window: 宿主声明的模型窗口；None表示没有声明，不校准。
        thread: 从中读取最近一次观测（见`observed_input`）。

    Returns:
        校准后的输入上限，单位是 UTF-8 字节，不超过`window.max_input_bytes`；没有窗口或还没有
        观测时为None，Planner沿用自己的固定上限。本函数不与固定上限比较，Context Planner
        （`context.engine._step_limits`）只在它大于固定上限时采用，因此校准只放宽。
    """
    observation = _observation(window, thread)
    if window is None or observation is None:
        return None
    return observation.input_limit_utf8_bytes(window)


def backoff_ceiling_utf8_bytes(window: CompactionTokenWindow | None, thread: Thread) -> int | None:
    """计算退避的历史上限：跳过压缩后的退避只在这个历史字节数以下生效。

    取值与触发点的上限相同：历史再增长四分之一仍在输入上限之内。跳过发生的位置可能远高于
    触发点（一个大工具结果把历史一步推过触发点），比例变化也会让输入上限变小；历史越过这里
    还不重试，下一个请求就可能放不下。

    Args:
        window: 宿主声明的模型窗口；None表示没有声明。
        thread: 从中读取最近一次观测（见`observed_input`）。

    Returns:
        历史上限，单位是 UTF-8 字节；没有窗口或还没有观测时为None，表示退避不设上限。
    """
    observation = _observation(window, thread)
    if window is None or observation is None:
        return None
    return _trigger_ceiling_utf8_bytes(observation, window)


def relaxed_target_limit_utf8_bytes(config: CompactionRuntimeConfig) -> int:
    """计算压缩目标允许放宽到的上限：近期完整组超过压缩目标时，目标最多放宽到目标与触发点的中点。

    公式：放宽上限 = (`target_history_tokens` + `trigger_history_tokens`) ÷ 2，向下取整。
    放宽只用于让压缩成立；压缩后的历史仍至少比触发点低一半间隔，不会每一步都再压缩。

    Args:
        config: 已校准的压缩配置（见`calibrated_compaction`）。

    Returns:
        目标放宽的上限，单位是 UTF-8 字节（估算器`utf8-bytes/v1`）。
    """
    return (config.policy.target_history_tokens + config.trigger_history_tokens) // 2


def _observation(window: CompactionTokenWindow | None, thread: Thread) -> InputObservation | None:
    """有声明窗口时取最近一次观测；没有窗口时不必读Thread，直接返回None。

    Args:
        window: 宿主声明的模型窗口；None表示没有声明。
        thread: 当前Thread的投影。

    Returns:
        `observed_input(thread)`的结果；`window`为None时直接返回None。
    """
    return observed_input(thread) if window is not None else None


def _trigger_ceiling_utf8_bytes(
    observation: InputObservation, window: CompactionTokenWindow
) -> int:
    """计算触发点的上限：输入上限扣除工具定义与指令后的五分之四。

    主动压缩被跳过后要等历史再增长四分之一才重试（`SKIPPED_COMPACTION_GROWTH`）。触发点停在
    这个位置，重试时历史增长后的请求仍不超过输入上限。
    公式：上限 = (校准输入上限 − `fixed_bytes`) × 4 ÷ 5。

    Args:
        observation: 最近一次观测。
        window: 宿主声明的模型窗口。

    Returns:
        触发点上限，单位是 UTF-8 字节。
    """
    grown, base = SKIPPED_COMPACTION_GROWTH
    # 历史可用的空间：校准输入上限中扣除工具定义与指令之后剩给模型历史的 UTF-8 字节数。
    history_room_utf8_bytes = observation.input_limit_utf8_bytes(window) - observation.fixed_bytes
    return history_room_utf8_bytes * base // grown
