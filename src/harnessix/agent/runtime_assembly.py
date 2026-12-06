"""`AgentRuntime`的装配：校验构造参数，登记全部工具，建立共用依赖、调度状态与各协作者。

`AgentRuntime.__init__`把宿主注入的端口收进`RuntimePorts`，连同行为选项交给`assemble_runtime`；
返回的`RuntimeCollaborators`列出一个Runtime实例的全部协作者，门面的每个公共方法委托给其中一个：

- `RuntimeLifetime`（`runtime_lifetime`）：`async with`的进入与退出。
- `TurnRecovery`（`turn_recovery`）：打开阶段恢复上次进程留下的活跃Turn。
- `PublicBoundary`（`public_boundary`）：`validate_public_input`、`validate_public_output`、
  `validate_public_frame`。
- `ThreadLifecycle`、`ThreadForker`（`thread_lifecycle`）：`create_thread`、`resume_thread`、
  `archive_thread`；`fork_thread`。
- `TurnAdmission`（`turn_admission`）：`accept_turn`、`accept_retry_turn`，以及执行入口共用的
  接纳步骤。
- `TurnRunner`、`TurnRetrier`、`TurnResumer`（`turn_running`）：`run_turn`、`retry_turn`、
  `resume_turn`。
- `BoundedTurnRun`（`turn_bounded_run`）：在时间预算内执行Turn循环，并把结局落为持久状态。
- `TurnDriver`、`ModelStepOpener`（`turn_drive`）：Turn循环。
- `TurnCanceller`（`turn_cancellation`）：`cancel`，以及调用方Task被收回时的取消落账。
- `TurnInputs`（`turn_inputs`）：`steer_turn`、`reply_question`。
- `ApprovalReplies`（`approval_replies`）：`reply_approval`。
- `AutomaticApprovals`（`automatic_approvals`）：宿主应答器的系统审批。
- `StepCollaborators`（`step_collaborators`）：宿主说明、压缩、请求组装、采样、步骤关闭、工具
  执行、终结。

共用的可变调度状态归`RuntimeState`，端口与提交方法归`KernelServices`；协作者只经这两个对象与构造时
给出的其他协作者工作，不读取`AgentRuntime`的成员。

本模块不负责：读写Session、取得Session的宿主身份、启动任何Task；这些发生在Runtime打开之后。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from harnessix.agent.approval_replies import ApprovalReplies
from harnessix.agent.automatic_approvals import AutomaticApprovals
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.ports import (
    ApprovalResponder,
    ModelToolView,
    NoTools,
    ScopedToolRuntime,
    ToolRuntime,
    ToolStepNoticeSource,
    TrustedActionGateway,
)
from harnessix.agent.public_boundary import PublicBoundary
from harnessix.agent.runtime_configuration import (
    builtin_tool_definitions,
    require_matching_artifact_publisher,
    require_unique_tool_names,
    resolve_artifact_access,
    select_artifact_verifier,
    validate_runtime_switches,
)
from harnessix.agent.runtime_lifetime import RuntimeLifetime
from harnessix.agent.runtime_options import RuntimeOptions, validated_runtime_options
from harnessix.agent.runtime_state import RuntimeState
from harnessix.agent.session_baseline import WorkspaceChangeObserver
from harnessix.agent.step_collaborators import StepCollaborators, build_step_collaborators
from harnessix.agent.telemetry import KernelTelemetry
from harnessix.agent.thread_lifecycle import ThreadForker, ThreadLifecycle
from harnessix.agent.tool_catalog import ToolCatalog, validate_tool_contract
from harnessix.agent.trusted_action_runtime import (
    action_definitions,
    build_trusted_action_runtime,
)
from harnessix.agent.turn_admission import TurnAdmission
from harnessix.agent.turn_bounded_run import BoundedTurnRun
from harnessix.agent.turn_cancellation import TurnCanceller
from harnessix.agent.turn_drive import ModelStepOpener, TurnDriver
from harnessix.agent.turn_inputs import TurnInputs
from harnessix.agent.turn_recovery import TurnRecovery
from harnessix.agent.turn_running import (
    TurnExecutionCollaborators,
    TurnResumer,
    TurnRetrier,
    TurnRunner,
)
from harnessix.artifacts.ports import (
    ArtifactAccessScope,
    ArtifactPublisher,
    ArtifactReferenceVerifier,
)
from harnessix.context.compaction_runtime_contracts import CompactionRuntimeConfig
from harnessix.context.ports import AsyncContextPlanner, ContextPlanner
from harnessix.context.tool_result_contracts import ToolResultViewPolicy
from harnessix.domain.models import ToolDescriptor
from harnessix.domain.publication import PublicOutputProtection
from harnessix.models.contracts import ModelProvider
from harnessix.observability.core import NoOpObservability, Observability
from harnessix.session.ports import SessionStore
from harnessix.thread.models import ItemDelta


@dataclass(frozen=True, slots=True, kw_only=True)
class RuntimePorts:
    """宿主构造`AgentRuntime`时注入的全部端口与回调；每个字段的含义见构造函数的同名参数。

    生命周期：`AgentRuntime.__init__`创建一次，只在`assemble_runtime`执行期间使用。
    """

    # Session端口。
    store: SessionStore
    # 主模型Provider。
    provider: ModelProvider
    # 旧工具入口（不带执行范围）；None表示不使用。
    tools: ToolRuntime | None
    # 带执行范围的工具入口；None表示不使用。
    scoped_tools: ScopedToolRuntime | None
    # Trusted Action Gateway；None表示不接入Trusted Action。
    trusted_actions: TrustedActionGateway | None
    # Artifact发布器；None表示工具不得返回Artifact载荷。
    artifacts: ArtifactPublisher | None
    # 公开输出保护（Secret扫描）；None表示不做入站与出站检查。
    public_output_protection: PublicOutputProtection | None
    # 模型历史中Artifact引用的验证器；None时改用`artifacts`。
    artifact_verifier: ArtifactReferenceVerifier | None
    # 当前Workspace对Artifact的访问能力；None时取实现了该能力的`scoped_tools`。
    artifact_access: ArtifactAccessScope | None
    # 宿主的live-only增量回调；None表示不回调。
    on_delta: Callable[[ItemDelta], None] | None
    # Trace与指标出口；None时使用`NoOpObservability`。
    observability: Observability | None
    # 故障注入回调，参数是注入点名；None时为不做任何事的函数。
    fault: Callable[[str], None] | None
    # 同步Context Planner；与`async_context`互斥。
    context: ContextPlanner | None
    # 异步Context Planner；与`context`互斥。
    async_context: AsyncContextPlanner | None
    # 工具结果在模型历史中的视图策略；None时使用默认策略。
    tool_result_view_policy: ToolResultViewPolicy | None
    # 宿主工具视图；None表示向模型展示全部可广告工具。
    model_tool_view: ModelToolView | None
    # 自动压缩配置；None表示不自动压缩。
    compaction: CompactionRuntimeConfig | None
    # 生成压缩摘要使用的Provider；必须与`compaction`同时提供或同时省略。
    summary_provider: ModelProvider | None
    # 宿主应答器，对Trusted Action审批当场给出系统决定；None表示全部审批交给人工。
    approval_responder: ApprovalResponder | None
    # 工具步骤说明的来源；None表示不补发。
    step_notices: ToolStepNoticeSource | None
    # 会话基线的Workspace观察端口；提供即启用会话基线。
    session_baseline: WorkspaceChangeObserver | None


@dataclass(frozen=True, slots=True, kw_only=True)
class RuntimeCollaborators:
    """一个`AgentRuntime`实例的全部协作者；`assemble_runtime`创建一次，随Runtime存续，字段不再替换。"""

    # 协作者共用的端口、行为选项与提交方法。
    services: KernelServices
    # 协作者共用的可变调度状态：打开标志、Thread锁表、正在执行的Turn表、增量订阅者。
    state: RuntimeState
    # 执行Turn各步骤的协作者（宿主说明、压缩、请求组装、采样、步骤关闭、工具执行、终结）。
    steps: StepCollaborators
    # 公共边界的保护检查。
    boundary: PublicBoundary
    # Runtime的打开与关闭。
    lifetime: RuntimeLifetime
    # 打开阶段对活跃Turn的恢复。
    recovery: TurnRecovery
    # Thread的创建、重新附着与归档。
    threads: ThreadLifecycle
    # Thread的Fork。
    forker: ThreadForker
    # Turn的接纳。
    admission: TurnAdmission
    # 接受并执行新Turn。
    runner: TurnRunner
    # 创建并执行Retry Turn。
    retrier: TurnRetrier
    # 显式续跑停在持久边界的Turn。
    resumer: TurnResumer
    # Turn的取消。
    canceller: TurnCanceller
    # Steering与提问的回答。
    inputs: TurnInputs
    # 审批的答复。
    replies: ApprovalReplies
    # 宿主应答器的系统审批。
    automatic_approvals: AutomaticApprovals
    # 实际使用的工具入口：配置了带执行范围的入口时是它，否则是旧入口；两者都没有配置时是`NoTools`。
    tools: ToolRuntime | ScopedToolRuntime


def _checked_options(ports: RuntimePorts, options: RuntimeOptions) -> RuntimeOptions:
    """校验端口组合与行为选项，返回归一后的选项；任何不合法都在建立状态之前抛出。

    依次核对：互斥与成对的端口及两个数值开关（`validate_runtime_switches`）、其余行为选项
    （`validated_runtime_options`）、Artifact发布器与Session及Scoped入口一致
    （`require_matching_artifact_publisher`）。

    Args:
        ports: 宿主注入的端口。
        options: 宿主给出的行为选项。

    Returns:
        归一后的行为选项。

    Raises:
        KernelError: 见`assemble_runtime`列出的校验错误。
    """
    validate_runtime_switches(
        options.max_parallel_tools,
        options.questions_enabled,
        (ports.tools, ports.scoped_tools),
        (ports.context, ports.async_context),
        (ports.compaction, ports.summary_provider),
    )
    checked = validated_runtime_options(options)
    require_matching_artifact_publisher(ports.artifacts, ports.store, ports.scoped_tools)
    return checked


def _kernel_services(
    ports: RuntimePorts, options: RuntimeOptions, state: RuntimeState
) -> tuple[KernelServices, ToolRuntime | ScopedToolRuntime]:
    """登记全部工具并建立协作者共用的依赖；返回共用依赖与实际使用的工具入口。

    登记顺序：宿主工具入口的契约、Trusted Action的工具、按选项启用的内置工具；名称必须互不相同
    （`require_unique_tool_names`）。Trusted Action协调器在构造时就要拿到契约核对函数，因此先把
    一个空字典交给核对函数，全部工具登记进去之后再用同一个字典建目录。

    Args:
        ports: 宿主注入的端口，已通过`_checked_options`的校验。
        options: 归一后的行为选项。
        state: Runtime的调度状态；共用依赖的Thread锁、取消令牌与增量三个回调绑定到它的方法。

    Returns:
        共用依赖，以及实际使用的工具入口（见`RuntimeCollaborators.tools`）。

    Raises:
        KernelError: `artifact_store_mismatch`、`duplicate_tool`，以及工具契约或Trusted Action
            配置不合法时由对应模块抛出的错误。
    """
    telemetry = KernelTelemetry(ports.observability or NoOpObservability())
    legacy_tools = ports.tools if ports.tools is not None else NoTools()
    tools = ports.scoped_tools if ports.scoped_tools is not None else legacy_tools
    # `registered`先以空字典交给Trusted Action协调器的契约核对函数，下面`registered.update`之后
    # 核对函数看到的就是完整目录。
    host_definitions = tools.definitions()
    fault_hook = ports.fault or (lambda _: None)
    registered: dict[str, ToolDescriptor] = {}
    trusted = build_trusted_action_runtime(
        ports.trusted_actions,
        ports.store,
        state.lock,
        partial(validate_tool_contract, registered),
        fault_hook,
    )
    definitions = (
        *host_definitions,
        *action_definitions(trusted),
        *builtin_tool_definitions(
            planning_enabled=options.planning_enabled, questions_enabled=options.questions_enabled
        ),
    )
    verifier = select_artifact_verifier(ports.store, (ports.artifact_verifier, ports.artifacts))
    access = resolve_artifact_access(ports.artifact_access, ports.scoped_tools)
    require_unique_tool_names(definitions)
    registered.update({d.name: d.model_copy(deep=True) for d in definitions})
    services = KernelServices(
        store=ports.store,
        provider=ports.provider,
        summary_provider=ports.summary_provider,
        telemetry=telemetry,
        fault=fault_hook,
        thread_lock=state.lock,
        active_token=state.active_token,
        emit_delta=state.emit_delta,
        legacy_tools=legacy_tools,
        scoped_tools=ports.scoped_tools,
        catalog=ToolCatalog(registered, trusted, ports.model_tool_view),
        trusted_actions=trusted,
        artifacts=ports.artifacts,
        artifact_verifier=verifier,
        artifact_access=access,
        public_output_protection=ports.public_output_protection,
        context=ports.context,
        async_context=ports.async_context,
        tool_result_view_policy=(
            ports.tool_result_view_policy or ToolResultViewPolicy()
        ).model_copy(deep=True),
        step_notices=ports.step_notices,
        session_baseline=ports.session_baseline,
        compaction=(
            ports.compaction.model_copy(deep=True) if ports.compaction is not None else None
        ),
        options=options,
    )
    return services, tools


def _collaborators(
    services: KernelServices,
    state: RuntimeState,
    tools: ToolRuntime | ScopedToolRuntime,
    responder: ApprovalResponder | None,
) -> RuntimeCollaborators:
    """用同一份共用依赖与调度状态建立全部协作者，并把它们互相接好。

    各协作者的构造只记下依赖，不读写Session，也不启动任何Task。

    Args:
        services: 协作者共用的依赖。
        state: 协作者共用的调度状态。
        tools: 实际使用的工具入口，原样放进返回值。
        responder: 宿主应答器；None表示全部审批交给人工。

    Returns:
        一个Runtime实例的全部协作者。
    """
    steps = build_step_collaborators(services)
    boundary = PublicBoundary(services, state)
    canceller = TurnCanceller(services, state, steps.finisher)
    driver = TurnDriver(services, steps, ModelStepOpener(services, steps.compaction))
    bounded_run = BoundedTurnRun(services, steps, driver, canceller)
    replies = ApprovalReplies(services, state, boundary)
    approvals = AutomaticApprovals(services, responder, replies, bounded_run)
    execution = TurnExecutionCollaborators(
        bounded_run=bounded_run, approvals=approvals, canceller=canceller
    )
    admission = TurnAdmission(services, state, boundary)
    recovery = TurnRecovery(services, steps)
    return RuntimeCollaborators(
        services=services,
        state=state,
        steps=steps,
        boundary=boundary,
        lifetime=RuntimeLifetime(services, state, recovery),
        recovery=recovery,
        threads=ThreadLifecycle(services, state, boundary),
        forker=ThreadForker(services, state, boundary, steps.compaction),
        admission=admission,
        runner=TurnRunner(services, state, boundary, admission, execution),
        retrier=TurnRetrier(services, state, boundary, admission, execution),
        resumer=TurnResumer(services, state, steps.finisher, execution),
        canceller=canceller,
        inputs=TurnInputs(services, state, boundary),
        replies=replies,
        automatic_approvals=approvals,
        tools=tools,
    )


def assemble_runtime(ports: RuntimePorts, options: RuntimeOptions | None) -> RuntimeCollaborators:
    """校验构造参数，登记全部工具，建立共用依赖、调度状态与各协作者；不读写Session。

    步骤：
    1. 校验工具入口、Context Planner与压缩配置的组合，校验并归一行为选项，核对Artifact发布器与
       Session、Scoped入口一致（`_checked_options`）。
    2. 建立调度状态（`RuntimeState`）。
    3. 登记工具并建立`KernelServices`（`_kernel_services`）。
    4. 建立各协作者并互相接好（`_collaborators`）。

    任一步不合法时抛出`KernelError`，不返回任何对象；装配不打开Session，也不启动任何Task。

    Args:
        ports: 宿主注入的端口与回调。
        options: 行为选项；None表示全部取默认值（`RuntimeOptions()`）。

    Returns:
        一个Runtime实例的全部协作者。

    Raises:
        KernelError: `tool_concurrency_invalid`（并行上限不是 1 到 16 的整数）、
            `question_runtime_invalid`（`questions_enabled`不是`bool`）、`tool_runtime_conflict`、
            `context_runtime_conflict`、`compaction_runtime_incomplete`、
            `invalid_runtime_configuration`（布尔开关或完成守卫取值不合法）、
            `artifact_store_mismatch`、`duplicate_tool`，以及工具契约或Trusted Action配置不合法时
            由对应模块抛出的错误。
    """
    # 第 1 步：先校验全部开关与端口组合，任何不合法都在建立状态之前抛出。
    checked = _checked_options(ports, options if options is not None else RuntimeOptions())
    state = RuntimeState(ports.on_delta)
    # 第 3、4 步：共用依赖与各协作者；此后字段不再替换。
    services, tools = _kernel_services(ports, checked, state)
    return _collaborators(services, state, tools, ports.approval_responder)
