"""旧配置在核实过思考档位的模型上默认按中档思考：运行时补齐，不改配置文件。

0.10.0b23起向导为百炼qwen3.8-max与qwen3.8-flash写入思考协议和中档强度（ADR 0146）。
更早的配置要么没有思考协议、要么没有强度，模型都按服务端默认的最强档思考：负责人本机一个任务的
第一步想了11分23秒、用满32,768个输出Token，仍没有写出任何内容。此前只在启动时提示重新运行configure，
很容易被忽略。现在运行时按新配置的写法补上；显式设置过强度、思考上限或关闭思考的配置不受影响
（负责人2026-11-13决定）。
"""

from __future__ import annotations

from typing import Final

from harnessix.product_config.contracts import ModelProfile, ProviderDefinition
from harnessix.product_config.wizard import effort_tiers_verified, thinking_preset

# 旧配置没有设置思考强度时运行时补上的档位，与新向导写入的默认值相同。
DEFAULT_THINKING_EFFORT: Final = "medium"


def with_default_thinking_effort(
    definition: ProviderDefinition, profile: ModelProfile
) -> tuple[ProviderDefinition, ModelProfile]:
    """为旧配置补上默认思考强度：在已核实档位的模型上按中档；其余原样返回。

    条件（全部成立才补）：Profile没有设置思考强度与思考Token上限、没有关闭思考；端点不是
    自托管；该端点与模型已核实支持强度档位，且有思考预设；端点要么没有声明思考协议，要么声明的
    就是预设的协议。端点没有声明协议时同时补上预设的协议与工具选择设置。只改返回的副本，不改
    配置文件。

    Args:
        definition: 配置里的端点定义。
        profile: 配置里的Profile。

    Returns:
        二元组（端点定义，Profile）：补齐后的副本，或不满足条件时的原对象。
    """

    if (
        profile.thinking_effort is not None
        or profile.thinking_budget_tokens is not None
        or profile.thinking == "off"
        or definition.self_hosted
        or not effort_tiers_verified(definition.base_url, profile.model)
    ):
        return definition, profile
    preset = thinking_preset(definition.base_url, profile.model)
    if preset is None or definition.thinking_protocol not in (None, preset[0]):
        return definition, profile
    if definition.thinking_protocol is None:
        protocol, omit_tool_choice = preset
        definition = definition.model_copy(
            update={"thinking_protocol": protocol, "omit_tool_choice": omit_tool_choice}
        )
    return definition, profile.model_copy(update={"thinking_effort": DEFAULT_THINKING_EFFORT})
