"""模型Context规划：定义自动Compaction运行参数及边界。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Self

from pydantic import Field, model_validator

from harnessix.context.compaction_contracts import CompactionPolicy
from harnessix.domain.models import ContractModel


class CompactionRuntimeConfig(ContractModel):
    """显式开启轮前压缩；阈值与摘要请求上限均进入可验证配置。"""

    # 配置版本，固定为`harnessix.compaction-runtime/v1`。
    spec_version: Literal["harnessix.compaction-runtime/v1"] = "harnessix.compaction-runtime/v1"
    # 规划预算；其目标必须低于触发阈值。
    policy: CompactionPolicy
    # 模型历史估算超过它时，在下一模型步骤之前压缩；513到8,388,608，单位是上下文估算器的Token
    # （`utf8-bytes/v1`，1 Token = 1 个 UTF-8 字节）。
    trigger_history_tokens: int = Field(ge=513, le=8_388_608, strict=True)
    # 摘要请求的输出上限，1到65,536，单位是Provider的Token（作为摘要请求的最大输出Token数发送）。
    max_summary_output_tokens: int = Field(ge=1, le=65_536, strict=True)

    @model_validator(mode="after")
    def leaves_trigger_hysteresis(self) -> Self:
        """触发阈值必须高于压缩目标，压缩后的窗口不会立刻再次触发。

        Raises:
            ValueError: “自动压缩触发阈值必须高于候选窗口目标”。
        """
        if self.trigger_history_tokens <= self.policy.target_history_tokens:
            raise ValueError("自动压缩触发阈值必须高于候选窗口目标")
        return self


@dataclass(frozen=True, slots=True)
class CompactionTokenWindow:
    """声明的模型窗口（真实Token）：观测到真实输入用量后，据此校准估算器口径的压缩点与输入上限。

    估算器按UTF-8字节计，字节与Token之比随内容与线上格式变化；固定比例只在没有观测时使用。
    校准只放宽固定比例换算出的数值，换算后的输入上限不超过max_input_bytes。

    由`product_runtime.context_budget`在声明窗口时创建；未声明窗口时不存在，Runtime不校准。

    Attributes:
        window_tokens: 声明的模型Context窗口，单位是Provider的Token。
        input_limit_tokens: 窗口扣除输出与固定开销后的输入上限，单位是Provider的Token。
        trigger_divisor: 请求的真实输入达到窗口的1/trigger_divisor时触发压缩（产品取2或3）。
        target_divisor: 压缩目标为窗口的1/target_divisor（产品取4或6）。
        max_input_bytes: 校准后输入上限（估算器口径）的硬上限，即出站请求容量，单位是UTF-8字节。
    """

    window_tokens: int
    input_limit_tokens: int
    trigger_divisor: int
    target_divisor: int
    max_input_bytes: int
