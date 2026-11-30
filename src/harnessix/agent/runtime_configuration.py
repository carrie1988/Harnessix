"""`AgentRuntime`构造参数的校验与换算，以及持久审批能力的失败关闭规则。

本模块集中`AgentRuntime.__init__`用到的构造规则：开关与端口组合的校验、`RuntimeOptions`的换算、
Artifact发布器与Session的一致性、内置工具契约的登记与名称唯一；另有恢复与审批入口用来判断当前
Runtime能否处理某种持久审批的规则。所有校验失败时都抛出`KernelError`，不做部分配置。

本模块不负责：读写Session、建立协作者、调度Turn。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import cast

from harnessix.agent.completion_guard import CompletionGuardMode, completion_guard_mode
from harnessix.agent.kernel_services import RuntimeOptions
from harnessix.agent.planning import planning_tool_descriptor
from harnessix.agent.ports import ScopedToolRuntime
from harnessix.agent.truncation_recovery import recovery_switch
from harnessix.agent.turn_budget_compaction import UnknownUsagePolicy
from harnessix.artifacts.ports import (
    ArtifactAccessScope,
    ArtifactPublisher,
    ArtifactReferenceVerifier,
)
from harnessix.context.compaction_runtime_contracts import CompactionTokenWindow
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, RiskLevel, ToolDescriptor
from harnessix.session.ports import SessionStore
from harnessix.thread.models import (
    AskUserInput,
    ItemContent,
    PatchApprovalRequestContent,
    PatchBatchApprovalRequestContent,
    ProcessApprovalRequestContent,
    TrustedActionApprovalRequestContent,
)


def validate_runtime_switches(
    max_parallel_tools: int,
    enable_questions: bool,
    tool_runtimes: tuple[object | None, object | None],
    context_runtimes: tuple[object | None, object | None],
    compaction_runtimes: tuple[object | None, object | None],
) -> None:
    """校验互斥入口和必须成对提供的Runtime配置。

    按以下顺序核对，遇到第一条不满足即抛错，不做部分配置：
    1. `max_parallel_tools`必须是`int`本类（`bool`也拒绝），且在 1 到 16 之间（含两端）；
    2. `enable_questions`必须是`bool`本类；
    3. 旧工具入口与带执行范围的工具入口不能同时配置；
    4. 同步与异步Context Planner不能同时配置；
    5. 自动压缩配置与摘要Provider必须同时提供或同时不提供。

    Args:
        max_parallel_tools: 一步内并行执行的只读工具调用上限，单位是调用个数。
        enable_questions: 是否注册内置`ask_user`工具。
        tool_runtimes: `(tools, scoped_tools)`，即旧工具入口与带执行范围的工具入口；未配置的为None。
        context_runtimes: `(context, async_context)`，即同步与异步Context Planner；未配置的为None。
        compaction_runtimes: `(compaction, summary_provider)`，即自动压缩配置与摘要Provider；
            未配置的为None。

    Raises:
        KernelError: 依次为`tool_concurrency_invalid`、`question_runtime_invalid`、
            `tool_runtime_conflict`、`context_runtime_conflict`、`compaction_runtime_incomplete`。
    """

    if type(max_parallel_tools) is not int or not 1 <= max_parallel_tools <= 16:
        raise KernelError("tool_concurrency_invalid", "并行工具上限必须在1到16之间")
    if type(enable_questions) is not bool:
        raise KernelError("question_runtime_invalid", "提问能力开关必须是布尔值")
    if all(item is not None for item in tool_runtimes):
        raise KernelError("tool_runtime_conflict", "旧工具入口与 Scoped 入口不能同时配置")
    if all(item is not None for item in context_runtimes):
        raise KernelError("context_runtime_conflict", "同步与异步 Context 入口不能同时配置")
    if (compaction_runtimes[0] is None) != (compaction_runtimes[1] is None):
        raise KernelError(
            "compaction_runtime_incomplete",
            "自动压缩配置与摘要Provider必须同时提供",
        )


def ensure_approval_runtime(
    content: ItemContent,
    *,
    trusted_action_enabled: bool,
) -> None:
    """持久审批存在时要求能执行它的能力仍在；已删除的专用端口对应的审批只供读取。

    `ToolCallExecutor._apply_approval_gate`在调用已有审批Item时先调用本函数，再决定等待、消费
    决定还是放行。整组与单文件Patch的专用端口、0.5时期的Process Action审批都已删除，这类审批
    一律拒绝；Trusted Action审批只有在配置了Gateway时才能处理。其他审批种类直接通过。

    Args:
        content: 调用已有的审批Item的内容。
        trusted_action_enabled: 当前Runtime是否配置了Trusted Action协调器。

    Raises:
        KernelError: `patch_batch_not_enabled`，整组Patch审批；`patch_not_enabled`，单文件
            Patch审批；`legacy_process_state_archived`，Process Action审批；
            `trusted_action_not_enabled`，Trusted Action审批而`trusted_action_enabled`为False。
    """

    if isinstance(content, PatchBatchApprovalRequestContent):
        raise KernelError("patch_batch_not_enabled", "持久整组审批缺少原专用端口")
    if isinstance(content, PatchApprovalRequestContent):
        raise KernelError("patch_not_enabled", "持久单文件审批缺少原专用端口")
    if isinstance(content, ProcessApprovalRequestContent):
        raise KernelError(
            "legacy_process_state_archived",
            "历史Process Action审批仅供读取，不能在当前版本恢复执行",
        )
    if isinstance(content, TrustedActionApprovalRequestContent) and not trusted_action_enabled:
        raise KernelError("trusted_action_not_enabled", "持久Trusted Action审批缺少原Gateway")


def select_artifact_verifier(
    store: SessionStore, candidates: Sequence[ArtifactReferenceVerifier | None]
) -> ArtifactReferenceVerifier | None:
    """校验所有候选归属后选定首个验证器；不能跳过未选候选的同Session约束。

    产品调用顺序是`(artifact_verifier, artifacts)`：显式传入的验证器优先，否则用Artifact发布器
    （发布器也实现验证接口）。每个非None候选都必须绑定`store`，包括没有被选中的那个。

    Args:
        store: `AgentRuntime`使用的Session Store。
        candidates: 按优先级排列的候选验证器；None表示该位置未配置。

    Returns:
        第一个非None的候选；全部为None时为None，表示不核对模型历史里的Artifact引用（历史出现
        引用时，`CompactionCoordinator`以`context_artifact_verifier_required`失败）。

    Raises:
        KernelError: `artifact_store_mismatch`，任一非None候选的`session`不是`store`。
    """
    verifiers = tuple(v for v in candidates if v is not None)
    if any(v.session is not store for v in verifiers):
        raise KernelError(
            "artifact_store_mismatch", "模型历史Artifact验证器必须绑定同一Session和发布存储"
        )
    return verifiers[0] if verifiers else None


def _require_bool_switch(value: object, name: str) -> bool:
    """核对Runtime的显式开关是布尔值并原样返回；其余类型按配置错误拒绝。

    Args:
        value: 构造参数的原值；只接受`bool`本类，整数`0`、`1`也拒绝。
        name: 开关的中文名称，拼进错误信息。

    Returns:
        原样返回的布尔值。

    Raises:
        KernelError: `invalid_runtime_configuration`，`value`不是`bool`。
    """
    if type(value) is not bool:
        raise KernelError("invalid_runtime_configuration", f"{name}开关必须是布尔值")
    return value


def build_runtime_options(
    *,
    enable_questions: bool,
    enable_planning: bool,
    max_parallel_tools: int,
    normalize_stringified_arguments: bool,
    completion_guard: bool | CompletionGuardMode,
    unknown_usage: UnknownUsagePolicy,
    recover_truncated_replies: bool,
    history_notes: bool,
    limits_notice: bool,
    compaction_window: CompactionTokenWindow | None,
) -> RuntimeOptions:
    """把`AgentRuntime`的构造参数换算为`RuntimeOptions`，并校验只接受布尔值的开关。

    参数与`AgentRuntime.__init__`的同名参数含义相同。`history_notes`与`limits_notice`只有严格为True
    时才开启；其余开关的校验见各自的换算函数。`enable_questions`与`max_parallel_tools`已由
    `validate_runtime_switches`校验，`unknown_usage`与`compaction_window`原样传入，这里都不再校验。

    Args:
        enable_questions: 是否注册内置`ask_user`工具，对应`RuntimeOptions.questions_enabled`。
        enable_planning: 是否注册内置`update_plan`工具；必须是`bool`本类。
        max_parallel_tools: 一步内并行执行的只读工具调用上限，单位是调用个数（1 到 16）。
        normalize_stringified_arguments: 是否按工具Schema还原被字符串化的数组、对象参数；必须是
            `bool`本类。
        completion_guard: 完成守卫开关：True等同`"full"`，False等同`"off"`，或直接给出模式名
            `"off"`、`"interactive"`、`"full"`（`completion_guard_mode`）。
        unknown_usage: 已有尝试用量未知时是否继续发起付费请求的策略。
        recover_truncated_replies: 是否在回复被输出上限截断等可恢复情况下补发提示继续；必须是
            `bool`本类（`recovery_switch`）。
        history_notes: 预算与目录的宿主说明是否落为历史Item（ADR 0132）；只有`True`才开启，其他
            取值按关闭处理、不报错。
        limits_notice: 是否在Turn开头告知时限与调用上限（ADR 0180）；只有`True`才开启，其他取值
            按关闭处理、不报错。
        compaction_window: 模型窗口的Token声明；None表示不按真实输入Token校准。

    Returns:
        换算后的行为选项。

    Raises:
        KernelError: `invalid_runtime_configuration`，计划能力、参数字符串化还原、完成守卫或回复
            恢复的开关取值不合法。
    """
    if type(enable_planning) is not bool:
        raise KernelError("invalid_runtime_configuration", "计划能力开关必须是布尔值")
    return RuntimeOptions(
        questions_enabled=enable_questions,
        planning_enabled=enable_planning,
        max_parallel_tools=max_parallel_tools,
        normalize_stringified_arguments=_require_bool_switch(
            normalize_stringified_arguments, "参数字符串化还原"
        ),
        completion_guard=completion_guard_mode(completion_guard),
        unknown_usage=unknown_usage,
        recover_truncated_replies=recovery_switch(recover_truncated_replies),
        # ADR 0132：宿主说明落为历史Item；ADR 0180：Turn开头告知上限。
        history_notes=history_notes is True,
        limits_notice=limits_notice is True,
        compaction_window=compaction_window,
    )


def require_matching_artifact_publisher(
    artifacts: ArtifactPublisher | None,
    store: SessionStore,
    scoped_tools: ScopedToolRuntime | None,
) -> None:
    """核对Artifact发布器绑定的是同一个Session，且配置了带执行范围的工具入口。

    只有带执行范围的入口才能返回Artifact载荷；发布器绑定别的Session时，正文与结果会落在两个账本里。

    Args:
        artifacts: Artifact发布器；None表示未配置，直接通过。
        store: `AgentRuntime`使用的Session Store。
        scoped_tools: 带执行范围的工具入口；None表示未配置。

    Raises:
        KernelError: `artifact_store_mismatch`，配置了发布器而以上任一条不满足。
    """
    if artifacts is not None and (artifacts.session is not store or scoped_tools is None):
        raise KernelError(
            "artifact_store_mismatch", "Artifact 发布器必须绑定同一 Session 和 Scoped 入口"
        )


def _ask_user_tool_descriptor() -> ToolDescriptor:
    """返回内置`ask_user`工具的契约：只读、低风险、不需要审批、不并行。

    Returns:
        名称`ask_user`、版本`harnessix.ask-user/v1`、输入Schema取自`AskUserInput`的工具契约；
        描述文字会发给模型。
    """
    return ToolDescriptor(
        name="ask_user",
        version="harnessix.ask-user/v1",
        description="向用户提出一个阻塞性问题；只在缺少关键决策时使用。",
        input_schema=AskUserInput.model_json_schema(),
        effect_class=EffectClass.READ_ONLY,
        risk_level=RiskLevel.LOW,
        requires_idempotency=False,
        requires_approval=False,
        supports_reconciliation=False,
        supports_parallel_calls=False,
    )


def builtin_tool_definitions(
    *, planning_enabled: bool, questions_enabled: bool
) -> tuple[ToolDescriptor, ...]:
    """返回按开关启用的内置工具契约：先`update_plan`，后`ask_user`；两个开关都关闭时为空。

    Args:
        planning_enabled: 是否包含`update_plan`。
        questions_enabled: 是否包含`ask_user`。

    Returns:
        按上述顺序排列的工具契约元组；两个开关都关闭时为空元组。
    """
    definitions: tuple[ToolDescriptor, ...] = ()
    if planning_enabled:
        definitions = (*definitions, planning_tool_descriptor())
    if questions_enabled:
        definitions = (*definitions, _ask_user_tool_descriptor())
    return definitions


def resolve_artifact_access(
    artifact_access: ArtifactAccessScope | None, scoped_tools: ScopedToolRuntime | None
) -> ArtifactAccessScope | None:
    """返回当前Workspace的Artifact访问能力：显式传入的优先，否则取实现了该能力的Scoped入口。

    Args:
        artifact_access: 宿主显式传入的访问能力；None表示未传入。
        scoped_tools: 带执行范围的工具入口；它实现了`ArtifactAccessScope`（运行时`isinstance`
            判断）时才会被采用。

    Returns:
        显式传入的`artifact_access`；没有时为实现了该能力的`scoped_tools`；两者都没有时为None，
        此时模型历史出现Artifact引用会以`context_artifact_scope_required`失败。
    """
    return artifact_access or next(
        (
            cast(ArtifactAccessScope, access)
            for access in (scoped_tools,)
            if isinstance(access, ArtifactAccessScope)
        ),
        None,
    )


def require_unique_tool_names(definitions: Sequence[ToolDescriptor]) -> None:
    """核对全部已登记工具的名称互不相同。

    Args:
        definitions: 宿主工具入口、Trusted Action与内置工具的全部契约。

    Raises:
        KernelError: `duplicate_tool`，宿主工具、Trusted Action工具与内置工具中有同名工具。
    """
    if len({definition.name for definition in definitions}) != len(definitions):
        raise KernelError("duplicate_tool", "Tool 名称重复")
