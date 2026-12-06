"""`AgentRuntime`的行为选项：构造时确定、此后不变的开关与调节值（`RuntimeOptions`）及其校验。

宿主（产品组合、测试、示例）构造一个`RuntimeOptions`，以`options`参数交给`AgentRuntime`；Session、
Provider、工具入口等端口仍是构造函数各自的参数。`AgentRuntime.__init__`先用
`validated_runtime_options`校验并归一选项，再把归一后的对象放进`KernelServices.options`，各协作者
只读取归一后的值。

本模块不负责：端口组合的校验（`runtime_configuration.validate_runtime_switches`等），也不读写Session。
"""

from __future__ import annotations

from dataclasses import dataclass

from harnessix.agent.completion_guard import CompletionGuardMode, completion_guard_mode
from harnessix.agent.truncation_recovery import recovery_switch
from harnessix.agent.turn_budget_compaction import STOP_ON_UNKNOWN_USAGE, UnknownUsagePolicy
from harnessix.context.compaction_runtime_contracts import CompactionTokenWindow
from harnessix.domain.errors import KernelError


@dataclass(frozen=True, slots=True, kw_only=True)
class RuntimeOptions:
    """`AgentRuntime`构造时确定、此后不变的行为选项；宿主以`AgentRuntime(options=...)`传入。

    构造本对象不做校验；`AgentRuntime.__init__`用`validated_runtime_options`校验并归一，取值不合法
    时构造Runtime失败。不传任何选项时全部取默认值，内核保持最保守的行为。
    """

    # 是否注册内置的`ask_user`工具并接受提问回答；默认关闭，关闭时`reply_question`一律拒绝。
    # 必须是`bool`。
    questions_enabled: bool = False
    # 是否注册内置的`update_plan`工具并由内核原子发布计划；默认关闭。必须是`bool`。
    planning_enabled: bool = False
    # 一步内并行执行的只读工具调用上限，取值为 1 到 16 的整数；默认4。
    max_parallel_tools: int = 4
    # 是否按工具Schema还原被字符串化的数组/对象参数；默认保持Provider给出的原样参数。必须是`bool`。
    normalize_stringified_arguments: bool = False
    # 完成守卫模式：不像完成的纯文本回复改为补发继续提示；默认"off"，照常完成。校验时也接受
    # `True`（等同"full"）与`False`（等同"off"），归一后只会是模式名（见`completion_guard_mode`）。
    completion_guard: CompletionGuardMode = "off"
    # 已有尝试未完整报回用量时是否按预留额继续发起请求；默认停止，避免在费用不明时继续花钱。
    unknown_usage: UnknownUsagePolicy = STOP_ON_UNKNOWN_USAGE
    # 是否在回复被输出上限截断等可恢复情况下补发提示继续；默认关闭，按原错误失败。必须是`bool`。
    recover_truncated_replies: bool = False
    # 预算与目录的宿主说明是否落为历史Item（请求只追加，ADR 0132）；默认关闭，逐请求附加。只有严格为
    # `True`时开启，其他取值按关闭处理、不报错。
    history_notes: bool = False
    # 是否在Turn开头向模型说明时限与调用上限（ADR 0180，无人值守运行开启）；默认关闭。只有严格为
    # `True`时开启，其他取值按关闭处理、不报错。
    limits_notice: bool = False
    # 模型窗口的Token声明；提供时压缩触发点与Context输入上限按真实输入Token校准，默认None不校准。
    compaction_window: CompactionTokenWindow | None = None


def _require_bool_switch(value: object, name: str) -> bool:
    """核对Runtime的显式开关是布尔值并原样返回；其余类型按配置错误拒绝。

    Args:
        value: 选项的原值；只接受`bool`本类，整数`0`、`1`也拒绝。
        name: 开关的中文名称，拼进错误信息。

    Returns:
        原样返回的布尔值。

    Raises:
        KernelError: `invalid_runtime_configuration`，`value`不是`bool`。
    """
    if type(value) is not bool:
        raise KernelError("invalid_runtime_configuration", f"{name}开关必须是布尔值")
    return value


def validated_runtime_options(options: RuntimeOptions) -> RuntimeOptions:
    """校验宿主给出的行为选项，返回归一后的`RuntimeOptions`；不修改传入的对象。

    按以下顺序核对，遇到第一条不满足即抛错：`planning_enabled`必须是`bool`本类；
    `normalize_stringified_arguments`必须是`bool`本类；`completion_guard`归一为模式名
    （`completion_guard_mode`）；`recover_truncated_replies`必须是`bool`本类（`recovery_switch`）。
    `history_notes`与`limits_notice`只有严格为`True`时才开启。`questions_enabled`与
    `max_parallel_tools`已由`validate_runtime_switches`校验，`unknown_usage`与`compaction_window`
    原样保留，这里都不再校验。

    Args:
        options: 宿主构造的行为选项，字段含义见`RuntimeOptions`。

    Returns:
        归一后的行为选项：`completion_guard`是模式名，`history_notes`与`limits_notice`是布尔值。

    Raises:
        KernelError: `invalid_runtime_configuration`，计划能力、参数字符串化还原、完成守卫或回复
            恢复的开关取值不合法。
    """
    if type(options.planning_enabled) is not bool:
        raise KernelError("invalid_runtime_configuration", "计划能力开关必须是布尔值")
    return RuntimeOptions(
        questions_enabled=options.questions_enabled,
        planning_enabled=options.planning_enabled,
        max_parallel_tools=options.max_parallel_tools,
        normalize_stringified_arguments=_require_bool_switch(
            options.normalize_stringified_arguments, "参数字符串化还原"
        ),
        completion_guard=completion_guard_mode(options.completion_guard),
        unknown_usage=options.unknown_usage,
        recover_truncated_replies=recovery_switch(options.recover_truncated_replies),
        # ADR 0132：宿主说明落为历史Item；ADR 0180：Turn开头告知上限。
        history_notes=options.history_notes is True,
        limits_notice=options.limits_notice is True,
        compaction_window=options.compaction_window,
    )
