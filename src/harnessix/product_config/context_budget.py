"""正式Coding Agent的Context输入上限与压缩阈值换算。

职责：按Profile链声明的模型窗口（未声明时用产品固定上限）换算估算器口径的输入上限、压缩触发点与目标、
摘要容量，并据此给出Context限额与压缩运行配置；声明窗口时另给出真实Token口径的窗口，供Runtime在
观测到真实输入用量后校准（agent/compaction_calibration，ADR 0132）。非职责：系统指令、动态Context
Source与Runtime装配（见agent_context），也不读取或校验产品配置文件。
"""

from __future__ import annotations

from dataclasses import dataclass

from harnessix.context.compaction_contracts import CompactionPolicy
from harnessix.context.compaction_runtime_contracts import (
    CompactionRuntimeConfig,
    CompactionTokenWindow,
)
from harnessix.context.contracts import ContextLimits
from harnessix.product_config.contracts import CONTEXT_OVERHEAD_TOKENS, ContextCompaction
from harnessix.secrets.publication import MAX_SCAN_BYTES

# 没有声明模型窗口时的固定输入上限，单位是UTF-8字节（估算器`utf8-bytes/v1`）；压缩触发点与目标按它的
# 一半与四分之一。
PRODUCT_CONTEXT_INPUT_LIMIT_UTF8_BYTES = 262_144
# 估算器按UTF-8字节计（一个字节至多一个Token）。声明了模型窗口时按每Token 3字节换算：
# 实测代码与英文约3.5～4字节/Token（第10百分位3.53），偶发超窗由Provider超限后的被动压缩兜底。
# 这个比例只在还没有真实用量时使用：工具结果以紧凑文本发送时实测为3.7～6.3（中位4.9），按3换算的
# “窗口一半”实际在真实窗口的30%左右就触发。
_WINDOW_UTF8_BYTES_PER_TOKEN = 3
# 校准比例的上限：观测比例高于它时视为用量上报不可信（例如只报未命中缓存的输入），按它封顶。
_MAX_UTF8_BYTES_PER_TOKEN = 8
# 出站模型请求整体须通过公开输出保护扫描，其规范JSON至多MAX_SCAN_BYTES。估算已含历史、可执行工具
# 与指令的规范JSON；请求另带稳定线上目录与信封字段，为其保留四分之一扫描容量。单位是UTF-8字节。
_REQUEST_INPUT_CAP_UTF8_BYTES = MAX_SCAN_BYTES * 3 // 4
# 声明窗口时压缩触发点与目标各是换算窗口的几分之一（触发分母，目标分母）。产品默认在一半处压缩：
# 压缩有损且每次都要等摘要，交互使用不为累计Token提前压缩；三分之一只用于有累计Token预算的
# 无人值守任务（如评测）。
_COMPACTION_DIVISORS: dict[ContextCompaction, tuple[int, int]] = {
    "half_window": (2, 4),
    "third_window": (3, 6),
}


@dataclass(frozen=True, slots=True)
class ProductContextBudget:
    """Context输入上限与压缩阈值；除摘要输出Token外，单位都是UTF-8字节（估算器`utf8-bytes/v1`）。

    由`product_context_budget`创建，`agent_context.build_product_agent_context`据此生成Context
    限额与压缩运行配置；创建后不可变。这些字节数写入`ContextLimits`与压缩配置中以`_tokens`结尾的
    字段，那些字段名属于持久格式，沿用旧名。

    Attributes:
        input_limit_utf8_bytes: 一次请求的历史、工具定义与指令等输入的上限，单位是UTF-8字节。
        compaction_trigger_utf8_bytes: 历史的UTF-8字节数达到它时自动压缩。
        compaction_target_utf8_bytes: 压缩后历史应压到的UTF-8字节数。
        summary_output_tokens: 摘要请求的输出上限，单位是Provider报告的Token数。
        summary_reserve_utf8_bytes: 压缩时为摘要文本预留的空间，单位是UTF-8字节。
        token_window: 声明窗口时的真实Token口径窗口，Runtime据此校准压缩点；未声明时为`None`。
    """

    input_limit_utf8_bytes: int
    compaction_trigger_utf8_bytes: int
    compaction_target_utf8_bytes: int
    summary_output_tokens: int
    summary_reserve_utf8_bytes: int
    # 声明窗口时的真实Token口径；未声明窗口时为None，Runtime不校准。
    token_window: CompactionTokenWindow | None = None

    def context_limits(self, max_output_tokens: int) -> ContextLimits:
        """窗口按输入上限加输出预留与固定封装开销还原，Planner据此得到同一输入上限。

        公式：`context_window_tokens` = `input_limit_utf8_bytes` + `max_output_tokens` +
        `CONTEXT_OVERHEAD_TOKENS`（1536）。`ContextLimits`的可用输入 = 窗口 − 输出预留 −
        Provider开销（默认 512）− 安全余量（默认 1024），恰好还原为`input_limit_utf8_bytes`。
        这里的“窗口”是为还原输入上限而合成的数值，混合了UTF-8字节与Provider Token两种单位，
        不是模型的真实窗口。

        Args:
            max_output_tokens: 为模型输出预留的上限，单位是Provider报告的Token数。

        Returns:
            交给Context Engine的限额，其可用输入等于`input_limit_utf8_bytes`。
        """
        return ContextLimits(
            context_window_tokens=self.input_limit_utf8_bytes
            + max_output_tokens
            + CONTEXT_OVERHEAD_TOKENS,
            reserved_output_tokens=max_output_tokens,
        )

    def compaction_runtime(self, max_output_tokens: int) -> CompactionRuntimeConfig:
        """摘要输出不超过当前链的输出上限；压缩后原样保留最近两组。

        Args:
            max_output_tokens: 当前Profile链的输出上限，单位是Provider报告的Token数。

        Returns:
            压缩运行配置：触发点、目标、摘要预留与摘要输入上限取自本预算（UTF-8字节，写入沿用旧名
            的`*_tokens`字段），摘要输出上限取`max_output_tokens`与`summary_output_tokens`中较小者，
            保留最近 2 组历史。
        """
        return CompactionRuntimeConfig(
            policy=CompactionPolicy(
                target_history_tokens=self.compaction_target_utf8_bytes,
                summary_reserve_tokens=self.summary_reserve_utf8_bytes,
                max_summary_input_tokens=self.input_limit_utf8_bytes,
                retain_recent_groups=2,
            ),
            trigger_history_tokens=self.compaction_trigger_utf8_bytes,
            max_summary_output_tokens=min(max_output_tokens, self.summary_output_tokens),
        )


def product_context_budget(
    context_window_tokens: int | None, max_output_tokens: int, compaction: ContextCompaction
) -> ProductContextBudget:
    """声明窗口时按压缩点策略换算触发点与目标；未声明窗口时沿用固定输入上限与原摘要容量。

    half_window在窗口一半处压缩、压到四分之一；third_window在三分之一处压缩、压到六分之一。
    换算后的窗口与输入上限不超过出站请求扫描容量的四分之三，大窗口不会产生无法发出的请求。
    声明窗口时摘要预留至多占压缩目标的四分之一（上限20480字节；half_window时即窗口的十六分之一），
    摘要输出Token数按每Token 5字节从摘要预留换算（摘要预留 ÷ 5），至多4096 Token。
    声明窗口时另返回真实Token口径的窗口：Runtime观测到真实输入用量后，用实际的字节/Token比例重算
    触发点、目标与输入上限（只放宽），输入上限同样不超过出站请求扫描容量的四分之三。
    窗口或压缩点不合法时抛出ValueError，无副作用。

    声明窗口时的公式（字节均为估算器单位）：
    - 换算窗口 = min(窗口Token × 3, `_REQUEST_INPUT_CAP_UTF8_BYTES`)；
    - 触发点 = 换算窗口 ÷ 触发分母，目标 = 换算窗口 ÷ 目标分母（整除）；
    - 摘要预留 = min(20480, 目标 ÷ 4)，摘要输出Token = min(4096, 摘要预留 ÷ 5)；
    - 输入上限 = min((窗口Token − 输出上限 − 1536) × 3, `_REQUEST_INPUT_CAP_UTF8_BYTES`)。

    Args:
        context_window_tokens: Profile链声明的模型上下文窗口，单位是Provider报告的Token数；
            `None`表示未声明，此时使用固定输入上限`PRODUCT_CONTEXT_INPUT_LIMIT_UTF8_BYTES`。声明时必须
            大于 2 ×（输出上限 + 1536）且不超过 2097152。
        max_output_tokens: 为模型输出预留的上限，单位是Provider报告的Token数。
        compaction: 压缩点策略，`half_window`或`third_window`。

    Returns:
        输入上限与压缩阈值；声明窗口时带真实Token口径的窗口，否则`token_window`为`None`。

    Raises:
        ValueError: 压缩点策略不是两种之一，或声明的窗口不是`int`或超出上述范围。
    """
    if type(compaction) is not str or compaction not in _COMPACTION_DIVISORS:
        raise ValueError("压缩点策略必须是half_window或third_window")
    # 未声明窗口：固定上限，触发点为一半、目标为四分之一，摘要容量取固定值。
    if context_window_tokens is None:
        return ProductContextBudget(
            input_limit_utf8_bytes=PRODUCT_CONTEXT_INPUT_LIMIT_UTF8_BYTES,
            compaction_trigger_utf8_bytes=PRODUCT_CONTEXT_INPUT_LIMIT_UTF8_BYTES // 2,
            compaction_target_utf8_bytes=PRODUCT_CONTEXT_INPUT_LIMIT_UTF8_BYTES // 4,
            summary_output_tokens=2048,
            summary_reserve_utf8_bytes=12_288,
        )
    if (
        type(context_window_tokens) is not int
        or context_window_tokens <= 2 * (max_output_tokens + CONTEXT_OVERHEAD_TOKENS)
        or context_window_tokens > 2_097_152
    ):
        raise ValueError("模型上下文窗口须大于两倍输出上限与1536之和，且不超过2097152 Token")
    # 换算窗口：声明窗口按每Token 3 字节换成UTF-8字节，并受出站扫描容量限制。
    window_utf8_bytes = min(
        context_window_tokens * _WINDOW_UTF8_BYTES_PER_TOKEN, _REQUEST_INPUT_CAP_UTF8_BYTES
    )
    trigger_divisor, target_divisor = _COMPACTION_DIVISORS[compaction]
    compaction_target_utf8_bytes = window_utf8_bytes // target_divisor
    summary_reserve_utf8_bytes = min(20_480, compaction_target_utf8_bytes // 4)
    return ProductContextBudget(
        input_limit_utf8_bytes=min(
            (context_window_tokens - max_output_tokens - CONTEXT_OVERHEAD_TOKENS)
            * _WINDOW_UTF8_BYTES_PER_TOKEN,
            _REQUEST_INPUT_CAP_UTF8_BYTES,
        ),
        compaction_trigger_utf8_bytes=window_utf8_bytes // trigger_divisor,
        compaction_target_utf8_bytes=compaction_target_utf8_bytes,
        summary_output_tokens=min(4096, summary_reserve_utf8_bytes // 5),
        summary_reserve_utf8_bytes=summary_reserve_utf8_bytes,
        token_window=CompactionTokenWindow(
            window_tokens=context_window_tokens,
            input_limit_tokens=context_window_tokens - max_output_tokens - CONTEXT_OVERHEAD_TOKENS,
            trigger_divisor=trigger_divisor,
            target_divisor=target_divisor,
            max_input_bytes=min(
                context_window_tokens * _MAX_UTF8_BYTES_PER_TOKEN, _REQUEST_INPUT_CAP_UTF8_BYTES
            ),
        ),
    )
