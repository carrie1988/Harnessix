"""内核门面`AgentRuntime`：公共API、生命周期、启动恢复、Turn循环、审批与提问的答复、取消。

`AgentRuntime`协调Session CAS、Context、Provider、Tool、取消与恢复；全部持久状态只经Session
端口提交。各项内核职责由协作者承担（见`kernel_services`模块与`docs/modules/agent.md`的
“内核协作者划分”一节），本模块只保留门面独占的状态：Thread锁表、正在执行的Turn表（取消令牌与
所在Task）、增量订阅者，以及Turn循环`_drive`的调度。

并发约定：同一Thread的状态命令在该Thread的`RuntimeThreadLock`内串行执行，锁不可重入；不同
Thread可以并行。用户取消（`CancelToken`，表现为`TurnCancelled`）与宿主收回任务（父
`asyncio.Task`被取消，表现为`asyncio.CancelledError`）是两种不同的取消，分别落为不同的失败消息。

本模块重新导出压缩摘要指令`SUMMARY_INSTRUCTIONS`（定义在`compaction_runner`），测试从这里导入它
核对摘要请求的正文。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from functools import partial
from types import TracebackType
from typing import Literal, Self
from uuid import UUID, uuid5

from pydantic import JsonValue

from harnessix.agent.cancelled_turn_notice import cancelled_turn_notice_payloads
from harnessix.agent.compaction_runner import SUMMARY_INSTRUCTIONS as SUMMARY_INSTRUCTIONS
from harnessix.agent.compaction_runner import CompactionCoordinator
from harnessix.agent.completion_guard import (
    CompletionGuardMode,
)
from harnessix.agent.host_notices import HostNoticePublisher
from harnessix.agent.input_publication import protect_input
from harnessix.agent.interaction_replies import (
    find_approval,
    find_question,
    find_question_answer,
    require_answerable_question,
    require_decidable_by_kernel,
    require_open_approval,
)
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.model_request import ModelRequestBuilder, ModelStepInputs
from harnessix.agent.model_sampling import ModelSampler, ModelStepCloser
from harnessix.agent.ports import (
    ModelToolView,
    NoTools,
    ScopedToolRuntime,
    ToolRuntime,
    ToolStepNoticeSource,
    TrustedActionGateway,
)
from harnessix.agent.question_events import question_answer_events
from harnessix.agent.runtime_configuration import (
    build_runtime_options,
    builtin_tool_definitions,
    require_matching_artifact_publisher,
    require_unique_tool_names,
    resolve_artifact_access,
    select_artifact_verifier,
    validate_runtime_switches,
)
from harnessix.agent.runtime_recovery import (
    recoverable_compaction,
    result_resume_safe,
)
from harnessix.agent.runtime_thread_lock import RuntimeThreadLock
from harnessix.agent.session_baseline import (
    WorkspaceChangeObserver,
    baseline_announcement,
    baseline_loss_notice,
)
from harnessix.agent.telemetry import KernelTelemetry
from harnessix.agent.tool_catalog import ToolCatalog, validate_tool_contract
from harnessix.agent.tool_execution import ToolCallExecutor
from harnessix.agent.truncation_recovery import RecoverableReply
from harnessix.agent.trusted_action_runtime import (
    action_definitions,
    build_trusted_action_runtime,
    close_trusted_actions,
    record_trusted_action_decision,
    resume_after_approval,
    resume_trusted_action,
    synchronize_waiting_action,
)
from harnessix.agent.turn_admission import (
    require_no_legacy_process_approval,
    require_resumable_turn,
    require_retryable_source,
    require_same_turn_request,
    turn_request_fingerprint,
)
from harnessix.agent.turn_budget_compaction import (
    STOP_ON_UNKNOWN_USAGE,
    UnknownUsagePolicy,
)
from harnessix.agent.turn_finish import TurnFinisher
from harnessix.artifacts.ports import (
    ArtifactAccessScope,
    ArtifactPublisher,
    ArtifactReferenceVerifier,
)
from harnessix.artifacts.reclaim import ArtifactReclaimer, start_artifact_reclaim
from harnessix.context.compaction_runtime_contracts import (
    CompactionRuntimeConfig,
    CompactionTokenWindow,
)
from harnessix.context.contracts import (
    ContextInspectionRecord,
)
from harnessix.context.ports import AsyncContextPlanner, ContextPlanner
from harnessix.context.tool_result_contracts import ToolResultViewPolicy
from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.domain.ids import new_id
from harnessix.domain.models import (
    ApprovalDecision,
    ApprovalRecord,
    ToolDescriptor,
    TraceContext,
    utc_now,
)
from harnessix.domain.publication import (
    PublicOutputProtection,
    protect_json,
    protect_jsonl,
)
from harnessix.models.contracts import (
    ModelProvider,
    ModelRequest,
)
from harnessix.observability.core import NoOpObservability, Observability
from harnessix.session.ports import SessionStore
from harnessix.thread.approvals import (
    approval_for,
    approval_was_decided,
    overdue_wait,
    remaining_seconds,
)
from harnessix.thread.lifecycle import prepare_fork_snapshot
from harnessix.thread.models import (
    TERMINAL_TURNS,
    AgentFailure,
    Budget,
    EventDraft,
    EventPayload,
    Item,
    ItemDelta,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    ProcessApprovalRequestContent,
    TextContent,
    Thread,
    ThreadArchived,
    ThreadCreated,
    ThreadForked,
    ThreadForkSnapshotRecord,
    TrustedActionApprovalRequestContent,
    Turn,
    TurnStarted,
    TurnStateChanged,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn, pending_calls
from harnessix.tools.runtime import _drain

# Retry Turn的用户消息正文：`retry_turn`与`accept_retry_turn`把它作为新Turn的输入落账，并计入
# 请求指纹。正文要求模型先核对Workspace与持久效果事实，避免重复执行来源Turn已经完成的副作用。
# 这段文字会发给模型，属于提示词，不得改动。
RETRY_INSTRUCTIONS = (
    "继续完成上一轮未完成的请求。不要重复已完成的副作用；先核对当前Workspace与持久效果事实。"
)


# 宿主以系统身份当场决定的审批（ADR 0113：本机沙箱内的命令）；返回None表示交给人工。
ApprovalResponder = Callable[[TrustedActionApprovalRequestContent], ApprovalDecision | None]


# Fork快照的规格版本；v1只用于沿用升级前已经创建的子Thread。
type _ForkSpecVersion = Literal["harnessix.thread-fork/v1", "harnessix.thread-fork/v2"]


def _fork_spec_version(existing: Thread | None) -> _ForkSpecVersion:
    """返回冻结Fork快照使用的规格版本：已有子Thread时沿用它的版本，否则用`harnessix.thread-fork/v2`。

    沿用已有版本是为了让重复的Fork请求按同一规格重建快照，再与已有子Thread的快照逐字段比较
    （`_require_same_fork`）。

    Args:
        existing: 同一Fork请求先前创建的子Thread（`_load_existing_fork`的结果）；None表示还没有
            创建。

    Returns:
        `existing`带有Fork快照时返回快照记录的规格版本；否则返回`harnessix.thread-fork/v2`。
    """
    if existing is not None and existing.fork_snapshot is not None:
        return existing.fork_snapshot.spec_version
    return "harnessix.thread-fork/v2"


def _require_same_fork(
    existing: Thread, source: Thread, snapshot: ThreadForkSnapshotRecord
) -> None:
    """核对已存在的子Thread来自同一来源历史：Workspace相同，冻结的快照也相同。

    Args:
        existing: 同一Fork请求先前创建的子Thread。
        source: 本次在来源Thread锁内读取的来源Thread。
        snapshot: 本次按`existing`的规格版本重新冻结的快照。

    Raises:
        KernelError: `event_conflict`，同一Fork请求已经绑定了另一段来源历史。
    """
    if existing.workspace != source.workspace or existing.fork_snapshot != snapshot:
        raise KernelError("event_conflict", "Fork请求已绑定其他来源历史")


class AgentRuntime:
    """进程内 Kernel 宿主；不承担 CLI、模型 SDK、Shell 或 Sandbox 职责。

    职责：对外提供Thread与Turn的公共API（创建、Fork、归档Thread；接受、执行、重试、续跑、取消
    Turn；Steering；答复提问与审批）；在`async with`的进入阶段取得Session的Runtime宿主身份并恢复
    上次进程留下的活跃Turn，在退出阶段取消并回收仍在执行的Turn；以`_drive`调度Turn循环，各步骤
    交给`kernel_services`模块列出的协作者执行。

    创建与使用：产品组合、App Server、SDK与测试构造本对象，必须在`async with AgentRuntime(...)`
    之内调用公共方法，否则以`runtime_closed`拒绝。一个Session数据库同一时刻只允许一个打开的
    Runtime（`SessionStore.runtime_owner`，冲突时为`runtime_busy`）。

    并发：所有方法都在创建它的事件循环里使用。同一Thread的状态命令在该Thread的
    `RuntimeThreadLock`内串行；锁不可重入，持锁时不得再调用会取同一把锁的方法。正在执行的Turn
    登记在`_active`中，`cancel`经其中的取消令牌通知执行方，关闭时逐个取消并等待它们结束。

    Attributes:
        store: Session端口；全部持久事实只经它读写。
        provider: 主模型Provider。
        tools: 实际使用的工具入口：配置了`scoped_tools`时是它，否则是`tools`参数；两者都没有
            配置时是`NoTools`。
    """

    def __init__(
        self,
        store: SessionStore,
        provider: ModelProvider,
        tools: ToolRuntime | None = None,
        *,
        scoped_tools: ScopedToolRuntime | None = None,
        trusted_actions: TrustedActionGateway | None = None,
        artifacts: ArtifactPublisher | None = None,
        public_output_protection: PublicOutputProtection | None = None,
        artifact_verifier: ArtifactReferenceVerifier | None = None,
        artifact_access: ArtifactAccessScope | None = None,
        on_delta: Callable[[ItemDelta], None] | None = None,
        enable_questions: bool = False,
        enable_planning: bool = False,
        observability: Observability | None = None,
        fault: Callable[[str], None] | None = None,
        max_parallel_tools: int = 4,
        context: ContextPlanner | None = None,
        async_context: AsyncContextPlanner | None = None,
        tool_result_view_policy: ToolResultViewPolicy | None = None,
        model_tool_view: ModelToolView | None = None,
        compaction: CompactionRuntimeConfig | None = None,
        summary_provider: ModelProvider | None = None,
        normalize_stringified_arguments: bool = False,
        completion_guard: bool | CompletionGuardMode = False,
        unknown_usage: UnknownUsagePolicy = STOP_ON_UNKNOWN_USAGE,
        approval_responder: ApprovalResponder | None = None,
        recover_truncated_replies: bool = False,
        step_notices: ToolStepNoticeSource | None = None,
        session_baseline: WorkspaceChangeObserver | None = None,
        history_notes: bool = False,
        limits_notice: bool = False,
        compaction_window: CompactionTokenWindow | None = None,
    ) -> None:
        """创建Kernel宿主：校验构造参数，登记全部工具，建立共用依赖与各协作者；不读写Session。

        步骤：
        1. 校验工具入口、Context Planner与压缩配置的组合（`validate_runtime_switches`），把行为开关
           换算为`RuntimeOptions`（`build_runtime_options`）。
        2. 核对Artifact发布器与Session、Scoped入口一致（`require_matching_artifact_publisher`）。
        3. 登记工具：宿主工具入口的契约、Trusted Action的工具、按开关启用的内置工具；名称必须互不
           相同（`require_unique_tool_names`）。Trusted Action协调器在构造时就要拿到契约核对函数，
           因此先把一个空字典交给核对函数，全部工具登记进去之后再用它建目录。
        4. 建立`KernelServices`与各协作者（压缩、采样、关闭步骤、工具执行、终结、宿主说明）。

        任一步不合法时抛出`KernelError`，对象不可使用；构造不打开Session，也不启动任何Task。

        Args:
            store: Session端口；`__aenter__`时取得其Runtime宿主身份并初始化。
            provider: 主模型Provider。
            tools: 旧工具入口（不带执行范围）；None表示不使用旧入口。与`scoped_tools`互斥；两者都
                为None时使用`NoTools`（没有宿主工具）。
            scoped_tools: 带执行范围的工具入口；None表示不使用。配置了`artifacts`时必须提供。
            trusted_actions: Trusted Action Gateway；None表示不接入Trusted Action，此时持久的
                Trusted Action审批在答复时以`trusted_action_not_enabled`拒绝。
            artifacts: Artifact发布器；None表示工具不得返回Artifact载荷。必须绑定同一`store`，
                且必须同时提供`scoped_tools`。
            public_output_protection: 公开输出保护（Secret扫描）；None表示不做入站与出站检查。
            artifact_verifier: 模型历史中Artifact引用的验证器；None时改用`artifacts`，两者都为
                None时不提供验证器。两者中不为None的都必须绑定同一`store`。
            artifact_access: 当前Workspace对Artifact的访问能力；None时取实现了
                `ArtifactAccessScope`的`scoped_tools`，仍没有则为None。
            on_delta: 宿主的live-only增量回调，在所有订阅者之前调用；None表示不回调。它抛出的
                异常不被拦截，原样传给发出增量的调用方。
            enable_questions: 是否注册内置`ask_user`工具并接受`reply_question`；必须是`bool`。
            enable_planning: 是否注册内置`update_plan`工具并由内核原子发布计划；必须是`bool`。
            observability: Trace与指标出口；None时使用`NoOpObservability`（不导出）。
            fault: 故障注入回调，参数是注入点名（例如`runtime.before_approval_decision`）；测试
                用它在指定位置抛出异常或终止进程。None时为不做任何事的函数。
            max_parallel_tools: 一步内并行执行的只读工具调用上限，取值为 1 到 16 的整数；默认 4。
            context: 同步Context Planner；与`async_context`互斥；两者都为None时不准备Context。
            async_context: 异步Context Planner；与`context`互斥。
            tool_result_view_policy: 工具结果在模型历史中的视图策略；None时使用默认策略。
                保存的是深拷贝，调用方之后修改原对象不影响本Runtime。
            model_tool_view: 宿主工具视图，按当前Turn选出本步向模型展示的工具；None表示展示
                全部可广告工具。
            compaction: 自动压缩配置，保存深拷贝；None表示不自动压缩。必须与
                `summary_provider`同时提供或同时省略。
            summary_provider: 生成压缩摘要使用的Provider。
            normalize_stringified_arguments: 是否按工具Schema还原被字符串化的数组或对象参数；
                必须是`bool`。
            completion_guard: 完成守卫：`True`或`"full"`为完整模式，`False`或`"off"`为关闭，
                `"interactive"`为交互模式（见`completion_guard_mode`）。
            unknown_usage: 已有尝试未完整报回用量时的处理策略；默认`STOP_ON_UNKNOWN_USAGE`，
                不在费用不明时继续发起付费请求。
            approval_responder: 宿主应答器，对Trusted Action审批请求当场给出系统决定，返回None
                表示交给人工（ADR 0113）；参数为None表示全部审批交给人工。
            recover_truncated_replies: 回复被输出上限截断等可恢复情况下是否补发提示继续；必须是
                `bool`。
            step_notices: 工具步骤说明的来源；None表示不补发工具步骤说明。
            session_baseline: 会话基线的Workspace观察端口；提供即启用会话基线（ADR 0131）。
            history_notes: 预算与目录的宿主说明是否落为历史Item（ADR 0132）；只有严格为`True`
                时开启。
            limits_notice: 是否在Turn开头向模型说明时限与调用上限（ADR 0180）；只有严格为
                `True`时开启。
            compaction_window: 模型窗口的Token声明；提供时压缩触发点与Context输入上限按真实输入
                Token校准；None表示不校准。

        Raises:
            KernelError: `tool_concurrency_invalid`（并行上限不是 1 到 16 的整数）、
                `question_runtime_invalid`（`enable_questions`不是`bool`）、
                `tool_runtime_conflict`、`context_runtime_conflict`、
                `compaction_runtime_incomplete`、`invalid_runtime_configuration`（布尔开关或完成
                守卫取值不合法）、`artifact_store_mismatch`、`duplicate_tool`，以及工具契约或
                Trusted Action配置不合法时由对应模块抛出的错误。
        """
        # 第 1、2 步：先校验全部开关与端口组合，任何不合法都在建立状态之前抛出。
        validate_runtime_switches(
            max_parallel_tools,
            enable_questions,
            (tools, scoped_tools),
            (context, async_context),
            (compaction, summary_provider),
        )
        options = build_runtime_options(
            enable_questions=enable_questions,
            enable_planning=enable_planning,
            max_parallel_tools=max_parallel_tools,
            normalize_stringified_arguments=normalize_stringified_arguments,
            completion_guard=completion_guard,
            unknown_usage=unknown_usage,
            recover_truncated_replies=recover_truncated_replies,
            history_notes=history_notes,
            limits_notice=limits_notice,
            compaction_window=compaction_window,
        )
        require_matching_artifact_publisher(artifacts, store, scoped_tools)
        # 过期Artifact正文的后台回收器；`__aenter__`启动，`_close_runtime`停止；未启动时为None。
        self._reclaimer: ArtifactReclaimer | None = None
        self.store = store
        telemetry = KernelTelemetry(observability or NoOpObservability())
        self.provider = provider
        legacy_tools = tools if tools is not None else NoTools()
        self.tools = scoped_tools if scoped_tools is not None else legacy_tools
        # 第 3 步：登记工具。`registered`先以空字典交给Trusted Action协调器的契约核对函数，
        # 下面`registered.update`之后核对函数看到的就是完整目录。
        host_definitions = self.tools.definitions()
        fault_hook = fault or (lambda _: None)
        registered: dict[str, ToolDescriptor] = {}
        trusted = build_trusted_action_runtime(
            trusted_actions,
            store,
            self._lock,
            partial(validate_tool_contract, registered),
            fault_hook,
        )
        # 宿主以系统身份当场决定审批的应答器；只有审批入口使用，留在门面上。
        self._approval_responder = approval_responder
        definitions = (
            *host_definitions,
            *action_definitions(trusted),
            *builtin_tool_definitions(
                planning_enabled=enable_planning, questions_enabled=enable_questions
            ),
        )
        verifier = select_artifact_verifier(store, (artifact_verifier, artifacts))
        access = resolve_artifact_access(artifact_access, scoped_tools)
        require_unique_tool_names(definitions)
        registered.update({d.name: d.model_copy(deep=True) for d in definitions})
        # 门面独占的状态：增量回调与订阅者、宿主身份、打开标志、Thread锁表、正在执行的Turn表。
        self._on_delta = on_delta or (lambda _: None)
        # `subscribe_deltas`登记的live-only增量订阅者；订阅者故障不影响Provider流。
        self._delta_listeners: set[Callable[[ItemDelta], None]] = set()
        # 已进入的`store.runtime_owner()`上下文；None表示尚未打开或已经关闭。
        self._owner: AbstractAsyncContextManager[None] | None = None
        # 公共方法是否可用（`_ensure_open`）；`__aenter__`取得宿主身份后置为True，`__aexit__`一开始
        # 就置为False，关闭期间到达的新调用以`runtime_closed`拒绝。
        self._open = False
        # Thread ID到该Thread的Runtime锁；首次使用时登记，此后在本Runtime存续期间不删除。
        self._locks: dict[UUID, RuntimeThreadLock] = {}
        # 正在本Runtime执行的Turn：Turn ID到（Thread ID、取消令牌、执行它的asyncio Task）。
        # `run_turn`、`retry_turn`与`_resume_turn`登记并在结束时移除；`cancel`经令牌通知执行方，
        # `_close_runtime`取消令牌并等待这些Task结束。
        self._active: dict[UUID, tuple[UUID, CancelToken, asyncio.Task[object]]] = {}
        # 第 4 步：共用依赖与各协作者；此后字段不再替换。
        self._services = KernelServices(
            store=store,
            provider=provider,
            summary_provider=summary_provider,
            telemetry=telemetry,
            fault=fault_hook,
            thread_lock=self._lock,
            active_token=self._active_token,
            emit_delta=self._emit_delta,
            legacy_tools=legacy_tools,
            scoped_tools=scoped_tools,
            catalog=ToolCatalog(registered, trusted, model_tool_view),
            trusted_actions=trusted,
            artifacts=artifacts,
            artifact_verifier=verifier,
            artifact_access=access,
            public_output_protection=public_output_protection,
            context=context,
            async_context=async_context,
            tool_result_view_policy=(tool_result_view_policy or ToolResultViewPolicy()).model_copy(
                deep=True
            ),
            step_notices=step_notices,
            session_baseline=session_baseline,
            compaction=compaction.model_copy(deep=True) if compaction is not None else None,
            options=options,
        )
        self._notices = HostNoticePublisher(self._services)
        self._compaction_coordinator = CompactionCoordinator(self._services)
        self._request_builder = ModelRequestBuilder(self._services)
        self._sampler = ModelSampler(self._services)
        self._step_closer = ModelStepCloser(self._services)
        self._tool_executor = ToolCallExecutor(self._services)
        self._finisher = TurnFinisher(self._services)

    async def __aenter__(self) -> Self:
        """打开Runtime：取得Session的Runtime宿主身份，初始化Session，恢复上次进程留下的活跃Turn。

        流程：
        1. 已经打开（持有宿主身份）时以`runtime_open`拒绝，不改变任何状态。
        2. 进入`store.runtime_owner()`取得宿主身份；已有其他宿主时以`runtime_busy`失败，本对象
           保持未打开。
        3. 置为已打开，初始化Session（建立或升级存储结构）。
        4. 一次读取校验全部Thread（`recovery_threads`），对每个仍有活跃Turn的Thread执行
           `_recover`。任一Thread损坏时启动失败关闭，即使它没有活跃Turn。
        5. 启动过期Artifact正文的后台回收（ADR 0164）；发布器不支持回收时不启动。

        第 3 至 5 步抛出任何异常（包括`asyncio.CancelledError`）时：置为未打开，释放宿主身份，
        原样抛出；已经提交的恢复事实保留，下次打开时从新的持久状态继续恢复。

        Returns:
            本对象。

        Raises:
            KernelError: `runtime_open`、`runtime_busy`，Session初始化或校验失败，或恢复某个
                Turn失败（错误码见`_recover_open_turn`）。
        """
        if self._owner is not None:
            raise KernelError("runtime_open", "Runtime 不能重复打开")
        owner = self.store.runtime_owner()
        await owner.__aenter__()
        self._owner = owner
        self._open = True
        try:
            await self.store.initialize()
            for thread in await self.store.recovery_threads():
                await self._recover(thread)
            # 过期正文不自动回收会使工作区存储只增不减，最终每次归档都撞全局配额（ADR 0164）。
            self._reclaimer = await start_artifact_reclaim(self._services.artifacts)
        except BaseException:
            # 打开失败必须释放宿主身份，否则同一Session的下一个Runtime会一直以`runtime_busy`失败。
            self._open = False
            self._owner = None
            await owner.__aexit__(None, None, None)
            raise
        return self

    async def _recover(self, thread: Thread) -> None:
        """从最新持久事实恢复开放Turn；不确定外部效果保持UNKNOWN且不自动重放。

        在一个`recovery`遥测区间内处理`thread`的活跃Turn（`_recover_open_turn`）。Turn在恢复中被
        终结时，遥测带上终结的失败；Turn保持原状态时只记录状态。

        Args:
            thread: `SessionStore.recovery_threads`返回的Thread，`active_turn_id`不为None（由
                该方法保证，这里只断言）。

        Raises:
            KernelError: 见`_recover_open_turn`；异常经遥测区间记录后原样抛出，使启动失败。
        """
        assert thread.active_turn_id is not None
        turn = get_turn(thread, thread.active_turn_id)
        with self._services.telemetry.operation(
            "recovery",
            thread_id=thread.thread_id,
            turn_id=turn.turn_id,
            trace_context=turn.trace_context,
        ) as operation:
            recovered, was_terminated = await self._recover_open_turn(thread, turn)
            if was_terminated:
                operation.finish(recovered.status.value, recovered.error)
            else:
                operation.finish(recovered.status.value)

    async def _recover_open_turn(self, thread: Thread, turn: Turn) -> tuple[Turn, bool]:
        """按Turn停留的持久边界决定进程重启后如何处理它：保留原状态、交给协调器续跑，或者终结。

        规则按以下顺序应用：
        1. 停在`preparing_context`且有一次压缩恰好在当前序号完成摘要、尚未激活时，先激活该压缩
           窗口（`CompactionCoordinator.activate_window`）。
        2. `accepted`且执行方式为`deferred`：保留。App Server先持久化接受边界再异步驱动，宿主可能在
           调度前退出；此时尚未调用Provider或执行工具，同一`request_id`可以安全续跑。
        3. `waiting_input`：时间预算未用完时保留，否则以`time_budget_exceeded`终结。
        4. `executing_tools`且有安全的续跑边界（`result_resume_safe`）：保留，等待显式续跑。
        5. Trusted Action协调器能处理当前待执行调用时，交给它恢复（`resume_trusted_action`）。
        6. `waiting_action`：0.5时期的历史等待事实，保留，不改写、不重放、不终结。
        7. `waiting_approval`：见`_recover_waiting_approval`。
        8. 其余状态：以`interrupted`（`process_interrupted`）终结，不自动重放。

        本方法在启动阶段调用，不持有Thread锁；各协作者在需要时自行取锁。

        Args:
            thread: 启动时读取的Thread。
            turn: `thread`的活跃Turn。

        Returns:
            处理之后的Turn，以及它是否在本次恢复中被终结。

        Raises:
            KernelError: 激活压缩窗口、Trusted Action恢复或终结失败；Turn停在失败前已提交的状态。
        """
        # 规则 1：摘要已落账、窗口未激活的压缩，先补做激活。
        pending_compaction = recoverable_compaction(turn, thread.sequence)
        if turn.status == TurnStatus.PREPARING_CONTEXT and pending_compaction is not None:
            thread = await self._compaction_coordinator.activate_window(
                thread.thread_id,
                turn.turn_id,
                pending_compaction.plan.compaction_id,
            )
            turn = get_turn(thread, turn.turn_id)
        # 规则 2 至 4：停在安全边界的Turn保留原状，等待显式续跑或用户输入。
        if turn.status == TurnStatus.ACCEPTED and turn.execution_mode == "deferred":
            return turn, False
        if turn.status == TurnStatus.WAITING_INPUT:
            if remaining_seconds(turn) > 0:
                return turn, False
            return await self._fail_for_time_budget(thread.thread_id, turn.turn_id), True
        if turn.status == TurnStatus.EXECUTING_TOOLS and result_resume_safe(turn):
            return turn, False
        # 规则 5：执行边界归Trusted Action Gateway所有时，由协调器按稳定身份核对或续跑。
        action_turn = await resume_trusted_action(
            self._services.trusted_actions,
            thread,
            turn,
            pending_calls(turn),
            self._tool_executor.execute_calls,
        )
        if action_turn is not None:
            return action_turn, False
        # 规则 6、7：历史等待状态只供读取；等待审批的Turn按时间预算决定。
        if turn.status == TurnStatus.WAITING_ACTION:
            return turn, False
        if turn.status == TurnStatus.WAITING_APPROVAL:
            return await self._recover_waiting_approval(thread, turn)
        # 规则 8：无法证明外部效果安全，宁可中断，也不猜测执行结果后重放。
        interrupted = await self._finisher.finish(
            thread.thread_id,
            turn.turn_id,
            TurnStatus.INTERRUPTED,
            AgentFailure(code="process_interrupted", message="上次进程中断，未自动重放"),
        )
        return interrupted, True

    async def _recover_waiting_approval(self, thread: Thread, turn: Turn) -> tuple[Turn, bool]:
        """恢复停在`waiting_approval`的Turn：先与Trusted Action账本同步，再决定保留还是终结。

        时间预算未用完，或等待的是0.5时期的Process Action审批（只供读取）时保留；否则以
        `time_budget_exceeded`终结。

        Args:
            thread: 启动时读取的Thread。
            turn: `thread`中停在`waiting_approval`的活跃Turn。

        Returns:
            处理之后的Turn，以及它是否被终结。

        Raises:
            KernelError: 同步Router决定失败，或终结失败。
        """
        turn = await synchronize_waiting_action(self._services.trusted_actions, thread, turn)
        calls = pending_calls(turn)
        approval = approval_for(turn, calls[0]) if calls else None
        if remaining_seconds(turn) > 0 or (
            approval is not None and isinstance(approval.content, ProcessApprovalRequestContent)
        ):
            return turn, False
        return await self._fail_for_time_budget(thread.thread_id, turn.turn_id), True

    async def _fail_for_time_budget(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """以`failed`（`time_budget_exceeded`，“Turn 时间预算耗尽”）终结Turn，返回终结后的Turn。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 时间预算（`Budget.timeout_seconds`，从Turn创建起算的墙钟秒数）已经用完的Turn。

        Returns:
            终结后的Turn；Turn已经是终态时原样返回（见`TurnFinisher.finish`）。

        Raises:
            KernelError: 终结时核对待结算效果失败，或提交失败。
        """
        return await self._finisher.finish(
            thread_id,
            turn_id,
            TurnStatus.FAILED,
            AgentFailure(code="time_budget_exceeded", message="Turn 时间预算耗尽"),
        )

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """关闭Runtime：拒绝新的调用，在独立Task中完成关闭（`_close_runtime`），并保证它做完。

        流程：
        1. 置为未打开；此后公共方法以`runtime_closed`拒绝。
        2. 在新建的Task中执行`_close_runtime`，用`asyncio.shield`等待它。
        3. 调用本方法的Task在等待期间被取消时，关闭Task不随之取消：先等它真正结束（`_drain`，
           期间再到达的取消也不打断），再把`asyncio.CancelledError`原样抛出。关闭必须做完，
           否则会留下仍可提交事件的后台执行，宿主身份也不会释放。

        Args:
            exc_type: `async with`块内抛出的异常类型；正常退出时为None。
            exc: `async with`块内抛出的异常；正常退出时为None。
            traceback: 该异常的回溯；正常退出时为None。三者原样转交宿主身份上下文的退出。

        Raises:
            asyncio.CancelledError: 调用本方法的Task在关闭期间被取消；关闭已经完成。
        """
        self._open = False
        closing = asyncio.create_task(self._close_runtime(exc_type, exc, traceback))
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            await _drain(closing)
            raise

    async def _close_runtime(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """取消并回收正在执行的Turn，等待持锁操作结束，关闭各端口，最后释放宿主身份。

        流程：
        1. 对`_active`中每个Turn置位取消令牌（用户级取消：执行方在下一个检查点以`cancelled`
           终结Turn），并等待执行这些Turn的Task全部结束；Task的异常被收集，不在这里抛出。
        2. 依次取得再释放每个Thread锁：答复审批、答复提问、Steering与Thread操作不登记在
           `_active`中，关闭开始时仍持有锁的命令必须先提交完。
        3. 关闭Trusted Action协调器，停止Artifact回收器。
        4. 退出宿主身份上下文（`runtime_owner`），把`async with`块的异常信息原样转交。

        任一步抛出异常时后续步骤不再执行，异常原样抛出。

        Args:
            exc_type: 见`__aexit__`。
            exc: 见`__aexit__`。
            traceback: 见`__aexit__`。
        """
        # 第 1 步：用令牌取消而不是取消Task，使每个Turn都能提交确定的`cancelled`终态。
        tasks = []
        for _, token, task in tuple(self._active.values()):
            token.cancel()
            tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # 答复审批不占用模型运行槽；关闭仍须等待持有 Thread 锁的复核/决定提交。
        for lock in tuple(self._locks.values()):
            async with lock:
                pass
        # 第 3、4 步：先关闭各端口，最后释放宿主身份，此后另一个Runtime才能打开同一Session。
        close_trusted_actions(self._services.trusted_actions)
        if self._reclaimer is not None:
            await self._reclaimer.stop()
            self._reclaimer = None
        if self._owner is not None:
            await self._owner.__aexit__(exc_type, exc, traceback)
            self._owner = None

    def _ensure_open(self) -> None:
        """核对Runtime已经打开且尚未开始关闭；公共方法在做任何事之前调用。

        Raises:
            KernelError: `runtime_closed`，不在`async with AgentRuntime`之内，或已开始关闭。
        """
        if not self._open:
            raise KernelError("runtime_closed", "请在 async with AgentRuntime 中执行")

    def _lock(self, thread_id: UUID) -> asyncio.Lock:
        """返回Thread的Runtime锁；首次使用时创建并登记，同一Thread总是返回同一把锁。

        锁不可重入，只能由取得它的Task释放（见`RuntimeThreadLock`）。

        Args:
            thread_id: 要串行化状态命令的Thread。

        Returns:
            该Thread的`RuntimeThreadLock`。
        """
        return self._locks.setdefault(thread_id, RuntimeThreadLock())

    def _active_token(self, turn_id: UUID) -> CancelToken | None:
        """返回正在本Runtime执行的Turn的取消令牌；该Turn不在执行中时返回None。

        Args:
            turn_id: 要查询的Turn。

        Returns:
            Turn登记在`_active`中时返回其取消令牌；否则为None（Turn停在等待边界、已经终结，
            或由其他Runtime执行）。
        """
        active = self._active.get(turn_id)
        return active[1] if active else None

    def _require_thread_lock(self, thread_id: UUID) -> None:
        """仅核对本 Runtime 已登记锁的当前 Task 所有权，不创建锁。

        Args:
            thread_id: 要核对的Thread。

        Raises:
            KernelError: `runtime_thread_lock_unowned`，该Thread还没有登记锁，或当前Task没有
                持有这把锁。
        """
        lock = self._locks.get(thread_id)
        if type(lock) is not RuntimeThreadLock:
            raise KernelError("runtime_thread_lock_unowned", "当前 Task 未持有 Runtime Thread 锁")
        lock.require_current_owner()

    def subscribe_deltas(self, listener: Callable[[ItemDelta], None]) -> Callable[[], None]:
        """订阅live-only文本增量；持久恢复仍以ItemFinished和Replay为准。

        增量不持久化，订阅之前已经发出的增量不会补发。订阅者在发出增量的Task中同步调用，它抛出
        的`Exception`被忽略。本方法不要求Runtime已经打开。

        Args:
            listener: 接收每条`ItemDelta`的回调；同一个回调重复订阅只登记一次。

        Returns:
            取消订阅的函数；可以重复调用，回调已经移除时什么也不做。
        """

        self._delta_listeners.add(listener)

        def unsubscribe() -> None:
            """移除本次订阅的回调；回调已经移除时什么也不做。"""
            self._delta_listeners.discard(listener)

        return unsubscribe

    def _emit_delta(self, delta: ItemDelta) -> None:
        """把一条live-only增量交给构造时的`on_delta`回调与全部订阅者；不持久化。

        先调用`on_delta`，它抛出的异常原样抛出；再按订阅快照逐个调用订阅者，订阅者抛出的
        `Exception`被忽略，不影响其他订阅者。

        Args:
            delta: 内核协作者发出的live-only增量：模型正文、思考预览、生成进度与压缩提示。
        """
        self._on_delta(delta)
        for listener in tuple(self._delta_listeners):
            try:
                listener(delta)
            except Exception:
                # live-only消费者故障不能破坏Provider流或持久Session。
                continue

    async def validate_public_input(self, value: JsonValue) -> None:
        """协议和直接调用共用入站保护；独立父取消，不借用其他活跃Turn的Token。

        每次使用新建的取消令牌，入站检查不会因为某个活跃Turn被取消而中止。未配置公开输出保护
        时不检查。调用方必须在写入任何持久事实之前调用，被拒绝的输入不留下痕迹。

        Args:
            value: 用户可控的输入，已解析为JSON值（例如`{"answer": ...}`或整条协议消息）。

        Raises:
            KernelError: `runtime_closed`；检查未通过或没有做完时为输入侧错误码
                （`INPUT_FAILURE_CODES`的值之一，例如`public_input_secret_leak`）。
        """
        self._ensure_open()
        await protect_input(self._services.public_output_protection, value, CancelToken())

    async def validate_public_output(self, value: JsonValue) -> None:
        """新Receipt或Fork投影的完整检查，不据此授权未登记版本的历史正文。

        App Server在把命令结果、查询结果发给客户端之前调用。每次使用新建的取消令牌；未配置
        公开输出保护时不检查。

        Args:
            value: 即将公开的完整JSON值。

        Raises:
            KernelError: `runtime_closed`；检查未通过或没有做完时为输出侧错误码
                （`public_output_secret_leak`、`public_output_secret_unavailable`、
                `public_output_limit`、`public_output_timeout`、`public_output_protection_failed`）。
        """
        self._ensure_open()
        await protect_json(self._services.public_output_protection, value, CancelToken())

    async def validate_public_frame(self, body: bytes) -> None:
        """检查编码后的完整协议JSONL原字节；不根据预览或部分字段授权响应。

        App Server在写出每个协议帧之前调用。每次使用新建的取消令牌；未配置公开输出保护时
        不检查。

        Args:
            body: 编码完成、即将写出的完整JSONL字节。

        Raises:
            KernelError: `runtime_closed`；检查未通过或没有做完时为输出侧错误码。
        """
        self._ensure_open()
        await protect_jsonl(self._services.public_output_protection, body, CancelToken())

    async def create_thread(self, workspace: str, *, thread_id: UUID | None = None) -> Thread:
        """创建一个绑定`workspace`的新Thread；指定的`thread_id`已存在且Workspace相同时原样返回。

        流程：
        1. 对`workspace`做入站保护检查。
        2. 给出`thread_id`时先读取：已存在且Workspace相同则返回它（幂等）；Workspace不同则以
           `thread_create_conflict`拒绝；不存在（`thread_not_found`）时继续创建；其他读取错误
           原样抛出。
        3. 以期望序号 0 追加`ThreadCreated`；并发创建了同一ID时由Session的CAS拒绝。

        本方法不取Thread锁：新Thread的创建由Session的期望序号保证只成功一次。

        Args:
            workspace: Thread绑定的Workspace，由调用方给出，原样持久化。
            thread_id: 调用方指定的Thread ID，用于幂等创建；None时生成新ID。

        Returns:
            新创建的Thread，或已存在的同一Thread。

        Raises:
            KernelError: `runtime_closed`、入站保护拒绝、`thread_create_conflict`，或Session读取、
                追加失败。
        """
        self._ensure_open()
        await self.validate_public_input({"workspace": workspace})
        identity = thread_id or new_id()
        if thread_id is not None:
            try:
                existing = await self.store.get_thread(identity)
            except KernelError as error:
                if error.code != "thread_not_found":
                    raise
            else:
                if existing.workspace != workspace:
                    raise KernelError("thread_create_conflict", "Thread身份已绑定其他Workspace")
                return existing
        return await self.store.append(
            identity,
            [EventDraft(payload=ThreadCreated(workspace=workspace))],
            expected_sequence=0,
        )

    async def resume_thread(self, thread_id: UUID) -> Thread:
        """重新附着到已持久化Thread；恢复动作只发生在Runtime打开阶段。

        在Thread锁内读取投影，使返回值不会是某个状态命令提交到一半时的快照。本方法不写入事件，
        也不推进任何Turn；结果以`resume`遥测计数（`completed`或`rejected`）。

        Args:
            thread_id: 要附着的Thread。

        Returns:
            Thread当前投影的深拷贝。

        Raises:
            KernelError: `runtime_closed`、`thread_not_found`、`thread_archived`（已归档的
                Thread不能恢复），或Session读取失败。
        """
        self._ensure_open()
        try:
            async with self._lock(thread_id):
                thread = await self.store.get_thread(thread_id)
                if thread.archive is not None:
                    raise KernelError("thread_archived", "归档Thread不能恢复")
                resumed = thread.model_copy(deep=True)
                self._services.telemetry.thread_lifecycle("resume", "completed")
                return resumed
        except KernelError:
            self._services.telemetry.thread_lifecycle("resume", "rejected")
            raise

    async def fork_thread(
        self,
        source_thread_id: UUID,
        *,
        request_id: str,
        through_turn_id: UUID | None = None,
    ) -> Thread:
        """在终结Turn边界冻结只读模型历史，并以来源CAS创建独立Thread。

        步骤：
        1. 核对`request_id`长度为 1 至 256 个字符并做入站保护检查；子Thread的ID由来源Thread与
           `request_id`派生，同一请求总是得到同一个子Thread。
        2. 在来源Thread的锁内：读取来源与已存在的子Thread（`_load_existing_fork`）；冻结截至
           `through_turn_id`的模型历史（`prepare_fork_snapshot`），并核对历史引用的Artifact。
        3. 子Thread已存在时，核对它来自同一来源历史（`_require_same_fork`）并原样返回；否则对
           `ThreadForked`做公开输出检查，以来源序号CAS创建子Thread。

        任一步抛出`KernelError`时上报`fork rejected`遥测，不创建子Thread。

        Args:
            source_thread_id: 来源Thread。
            request_id: 调用方给出的Fork请求身份，长度 1 至 256 个Unicode字符；同一来源与同一
                `request_id`总是对应同一个子Thread，重复请求幂等。
            through_turn_id: 冻结历史截止的Turn（包含该Turn），必须已终结；None表示截至来源的
                最后一个Turn（来源还没有Turn时取它继承的Fork快照历史）。无论取哪个值，来源
                Thread都不能有活跃Turn，也不能已归档。

        Returns:
            新创建的子Thread，或同一请求先前创建的子Thread。

        Raises:
            KernelError: `runtime_closed`、`thread_fork_invalid`、`thread_fork_conflict`、
                `event_conflict`、`thread_busy`、`thread_archived`、`turn_not_found`、
                `sequence_conflict`（来源在冻结与创建之间发生变化）、快照或Artifact核对失败，
                或创建失败。
        """
        self._ensure_open()
        try:
            # 第 1 步：校验请求身份，并派生确定的子Thread ID（身份命名空间固定为v1）。
            if not request_id or len(request_id) > 256:
                raise KernelError("thread_fork_invalid", "Fork request_id长度必须为1到256")
            await self.validate_public_input({"request_id": request_id})
            destination_thread_id = uuid5(
                source_thread_id, f"harnessix.thread-fork/v1:{request_id}"
            )
            # 第 2 步：持有来源Thread的锁，冻结期间来源不会被本Runtime的其他命令改变。
            async with self._lock(source_thread_id):
                source = await self.store.get_thread(source_thread_id)
                existing = await self._load_existing_fork(destination_thread_id)
                prepared = prepare_fork_snapshot(
                    source,
                    request_id=request_id,
                    through_turn_id=through_turn_id,
                    policy=self._services.tool_result_view_policy,
                    spec_version=_fork_spec_version(existing),
                )
                if prepared.model_history is not None:
                    await self._compaction_coordinator.verify_history_artifacts(
                        source, prepared.model_history, CancelToken()
                    )
                # 事件ID由子Thread派生、时间取来源的`updated_at`，同一请求重复构造得到相同的事件，
                # Session据此把重复的Fork当作幂等。
                draft = EventDraft(
                    event_id=uuid5(destination_thread_id, "harnessix.thread-fork-event/v1"),
                    occurred_at=source.updated_at,
                    payload=ThreadForked(workspace=source.workspace, snapshot=prepared.snapshot),
                )
                # 第 3 步：已有子Thread时只核对来源一致；否则检查公开输出后以来源序号CAS创建。
                if existing is not None:
                    _require_same_fork(existing, source, prepared.snapshot)
                    self._services.telemetry.thread_lifecycle(
                        "fork", "completed", inherited_items=len(prepared.snapshot.items)
                    )
                    return existing
                await self.validate_public_output(draft.payload.model_dump(mode="json"))
                forked = await self.store.fork(
                    source_thread_id,
                    destination_thread_id,
                    draft,
                    expected_source_sequence=source.sequence,
                )
                self._services.telemetry.thread_lifecycle(
                    "fork",
                    "completed",
                    inherited_items=len(prepared.snapshot.items),
                )
                return forked
        except KernelError:
            self._services.telemetry.thread_lifecycle("fork", "rejected")
            raise

    async def _load_existing_fork(self, destination_thread_id: UUID) -> Thread | None:
        """读取同一Fork请求先前创建的子Thread；还没有创建时返回None。

        子Thread的ID沿用v1的身份命名空间，升级之后同一请求也不会生成第二个子Thread。

        Args:
            destination_thread_id: 由来源Thread与`request_id`派生的子Thread ID。

        Returns:
            已存在的子Thread；该ID上还没有Thread时为None。

        Raises:
            KernelError: `thread_fork_conflict`，该ID上已有一个不是Fork的Thread；读取失败时
                原样抛出。
        """
        try:
            existing = await self.store.get_thread(destination_thread_id)
        except KernelError as error:
            if error.code != "thread_not_found":
                raise
            return None
        if existing.fork_snapshot is None:
            raise KernelError("thread_fork_conflict", "目标Thread不是该请求的Fork")
        return existing

    async def archive_thread(self, thread_id: UUID, *, reason: str | None = None) -> Thread:
        """将无活跃Turn的Thread原子标记为只读归档；重复请求返回已有状态。

        流程：
        1. 对`reason`做入站保护检查。
        2. 在Thread锁内读取：已经归档时，原因相同则返回已有状态（遥测`idempotent`），原因不同
           则以`thread_archive_conflict`拒绝；有活跃Turn时以`thread_busy`拒绝。
        3. 以CAS追加`ThreadArchived`。归档之后不能再接受新Turn、恢复或作为Fork来源。

        任一步抛出`KernelError`时上报`archive rejected`遥测，不写入事件。

        Args:
            thread_id: 要归档的Thread。
            reason: 归档原因，原样持久化；None表示不记录原因。重复归档时必须与第一次相同。

        Returns:
            归档后的Thread；重复请求时为已有状态的深拷贝。

        Raises:
            KernelError: `runtime_closed`、入站保护拒绝、`thread_not_found`、
                `thread_archive_conflict`、`thread_busy`，或追加失败。
        """
        self._ensure_open()
        await self.validate_public_input({"reason": reason})
        try:
            async with self._lock(thread_id):
                thread = await self.store.get_thread(thread_id)
                if thread.archive is not None:
                    if reason != thread.archive.reason:
                        raise KernelError("thread_archive_conflict", "Thread已使用其他原因归档")
                    archived = thread.model_copy(deep=True)
                    self._services.telemetry.thread_lifecycle("archive", "idempotent")
                    return archived
                if thread.active_turn_id is not None:
                    raise KernelError("thread_busy", "活跃Turn结束前不能归档Thread")
                archived = await self.store.append(
                    thread_id,
                    [EventDraft(payload=ThreadArchived(reason=reason))],
                    expected_sequence=thread.sequence,
                )
                self._services.telemetry.thread_lifecycle("archive", "completed")
                return archived
        except KernelError:
            self._services.telemetry.thread_lifecycle("archive", "rejected")
            raise

    async def _accept(
        self,
        thread_id: UUID,
        turn_id: UUID,
        prompt: str,
        request_id: str,
        budget: Budget,
        trace_context: TraceContext | None,
        retry_of_turn_id: UUID | None = None,
        execution_mode: Literal["immediate", "deferred"] = "immediate",
    ) -> tuple[Turn, bool]:
        """以请求指纹幂等接纳Turn；冲突重用失败，deferred模式仅持久化不执行。

        步骤：
        1. 计算请求指纹（`turn_request_fingerprint`），对`TurnStarted`与用户消息做入站保护检查。
        2. 在Thread锁内：归档的Thread拒绝新Turn（`thread_archived`）；同一`request_id`已接纳过时，
           核对是同一请求（`require_same_turn_request`）并原样返回已有Turn；Retry时核对来源Turn
           （`require_retryable_source`）。
        3. 把`TurnStarted`、用户消息Item与取消说明（`cancelled_turn_notice_payloads`）在同一事务中
           以CAS追加。

        Args:
            thread_id: 接纳Turn的Thread。
            turn_id: 新Turn的ID：`run_turn`、`retry_turn`传入随机ID，`accept_turn`、
                `accept_retry_turn`传入由`request_id`派生的确定ID。重复请求时不使用它。
            prompt: 用户消息正文；Retry时是`RETRY_INSTRUCTIONS`。
            request_id: 调用方给出的请求身份；同一Thread内同一`request_id`只接纳一次。
            budget: 新Turn的资源预算，随`TurnStarted`持久化后不再改变。
            trace_context: 随`TurnStarted`持久化的Trace Context；None表示不记录。
            retry_of_turn_id: Retry的来源Turn；None表示普通Turn。
            execution_mode: `"immediate"`表示调用方随后立即驱动；`"deferred"`表示只持久化接受
                边界，由之后的`resume_turn`驱动，启动恢复也保留这类Turn。

        Returns:
            Turn，以及它是否由本次调用新建（重复请求返回已有Turn时为False）。

        Raises:
            KernelError: 入站保护拒绝、`thread_archived`、`request_conflict`、Retry来源不可重试，
                或提交失败；失败时不写入任何事件。
        """
        content = TextContent(kind="user_message", text=prompt)
        fingerprint = turn_request_fingerprint(prompt, budget, retry_of_turn_id, execution_mode)
        start = TurnStarted(
            request_id=request_id,
            request_fingerprint=fingerprint,
            retry_of_turn_id=retry_of_turn_id,
            execution_mode=execution_mode,
            budget=budget,
            trace_context=trace_context,
        )
        await self.validate_public_input(
            {"start": start.model_dump(mode="json"), "content": content.model_dump(mode="json")}
        )
        async with self._lock(thread_id):
            thread = await self.store.get_thread(thread_id)
            if thread.archive is not None:
                raise KernelError("thread_archived", "归档Thread不能接受新Turn")
            existing = next((t for t in thread.turns if t.request_id == request_id), None)
            if existing is not None:
                require_same_turn_request(existing, fingerprint, retry_of_turn_id, execution_mode)
                return existing, False
            if retry_of_turn_id is not None:
                require_retryable_source(thread, retry_of_turn_id)
            item_id = new_id()
            payloads: list[EventPayload] = [
                start,
                ItemStarted(item_id=item_id, content=content),
                ItemFinished(item_id=item_id, content=content, status=ItemStatus.COMPLETED),
                *cancelled_turn_notice_payloads(thread, turn_id, retry_of_turn_id=retry_of_turn_id),
            ]
            thread = await self.store.append(
                thread_id,
                [EventDraft(turn_id=turn_id, payload=p) for p in payloads],
                expected_sequence=thread.sequence,
            )
            return get_turn(thread, turn_id), True

    async def run_turn(
        self,
        thread_id: UUID,
        prompt: str,
        *,
        request_id: str,
        budget: Budget | None = None,
        trace_context: TraceContext | None = None,
    ) -> Turn:
        """接受并在当前Task中执行一个新Turn，直到它终结或停在等待边界（提问、人工审批）。

        流程：
        1. 对`trace_context`做入站保护检查；生成随机的Turn ID与新的取消令牌，把（Thread、令牌、
           当前Task）登记到`_active`，使`cancel`与关闭能找到正在执行的Turn。
        2. 在`turn`遥测区间内接纳Turn（`_accept`，执行方式`immediate`）。`request_id`已被接纳过
           时不再执行，直接取已有Turn作为结果。
        3. 新接纳的Turn交给`_continue`驱动；`_continue`把Turn循环中的错误、用户取消与超时都
           落为终态并返回。
        4. 结果停在宿主可以当场决定的审批时，由宿主应答器批准并继续
           （`_settle_automatic_approvals`）。
        5. 无论成败，从`_active`移除登记。

        调用本方法的Task被取消（`asyncio.CancelledError`）时：重新读取持久事实，若Turn已经接纳
        且仍是活跃Turn，则以`cancelled`（“调用方任务取消”）终结它，然后原样抛出取消。

        Args:
            thread_id: 接纳Turn的Thread。
            prompt: 用户消息正文。
            request_id: 调用方给出的请求身份，用于幂等接纳。
            budget: Turn的资源预算；None时使用`Budget()`的默认值。
            trace_context: 上游Trace Context，作为`turn`遥测区间的父；None表示以当前上下文为父。

        Returns:
            终结的Turn，或停在`waiting_input`、`waiting_approval`的Turn；`request_id`重复时为
            已有Turn的当前状态。

        Raises:
            KernelError: `runtime_closed`、入站保护拒绝、接纳失败（见`_accept`）、终结Turn本身
                失败，或宿主应答器的决定提交失败。Turn循环中的错误已由`_continue`落为`failed`
                终态，不再抛出。
            asyncio.CancelledError: 调用本方法的Task被取消。
        """
        self._ensure_open()
        if trace_context is not None:
            await self.validate_public_input(trace_context.model_dump(mode="json"))
        limits = budget or Budget()
        # 第 1 步：先登记再接纳，接纳完成的瞬间`cancel`就能找到这个Turn的令牌。
        turn_id = new_id()
        token = CancelToken()
        task = asyncio.current_task()
        assert task is not None
        self._active[turn_id] = (thread_id, token, task)
        try:
            with self._services.telemetry.operation(
                "turn",
                thread_id=thread_id,
                turn_id=turn_id,
                trace_context=trace_context,
            ) as operation:
                turn, accepted = await self._accept(
                    thread_id,
                    turn_id,
                    prompt,
                    request_id,
                    limits,
                    self._services.telemetry.trace_context() or trace_context,
                )
                operation.bind_turn(turn.turn_id)
                # 第 3、4 步：只驱动本次新接纳的Turn；重复请求返回已有Turn，不再驱动。
                result = await self._continue(thread_id, turn_id, token) if accepted else turn
                result = await self._settle_automatic_approvals(thread_id, turn_id, token, result)
                operation.finish(result.status.value, result.error)
                return result
        except asyncio.CancelledError:
            # 接受事务的 commit 可能已经成功；取消后重新读取持久事实。
            await self._cancel_task(thread_id, turn_id)
            raise
        finally:
            self._active.pop(turn_id, None)

    async def accept_turn(
        self,
        thread_id: UUID,
        prompt: str,
        *,
        request_id: str,
        budget: Budget | None = None,
        trace_context: TraceContext | None = None,
    ) -> Turn:
        """只提交Turn接受边界；供产品服务在响应前持久化用户输入。

        Turn以执行方式`deferred`接纳：不打开Provider流，也不执行工具。App Server先调用本方法
        并响应客户端，再在后台任务中以`resume_turn`驱动；宿主在驱动之前退出时，启动恢复保留
        这个`accepted`边界，之后仍可安全续跑。

        Args:
            thread_id: 接纳Turn的Thread。
            prompt: 用户消息正文。
            request_id: 调用方给出的请求身份；Turn ID由Thread与它确定性派生，重复请求得到同一
                Turn。
            budget: Turn的资源预算；None时使用`Budget()`的默认值。
            trace_context: 随`TurnStarted`持久化的Trace Context；None表示不记录。

        Returns:
            新接纳的`accepted` Turn；`request_id`重复时为已有Turn的当前状态。

        Raises:
            KernelError: `runtime_closed`，或接纳失败（见`_accept`）。
        """

        self._ensure_open()
        turn_id = uuid5(thread_id, f"harnessix.turn/v1:{request_id}")
        turn, _ = await self._accept(
            thread_id,
            turn_id,
            prompt,
            request_id,
            budget or Budget(),
            trace_context,
            execution_mode="deferred",
        )
        return turn

    async def retry_turn(
        self,
        thread_id: UUID,
        source_turn_id: UUID,
        *,
        request_id: str,
        budget: Budget | None = None,
        trace_context: TraceContext | None = None,
    ) -> Turn:
        """从最新可重试终态创建新Turn；不重开来源，也不自动越过未知效果。

        流程与`run_turn`相同，区别是：用户消息是`RETRY_INSTRUCTIONS`，`TurnStarted`记录来源
        Turn，接纳时核对来源可以重试（`require_retryable_source`），遥测区间名为`retry`。来源
        Turn保持原样，它的错误、用量与Item仍可审计。

        Args:
            thread_id: 来源Turn所在的Thread。
            source_turn_id: 要重试的来源Turn：必须是Thread中最新的Turn，状态为`failed`、
                `cancelled`或`interrupted`，且没有结果为`unknown`的工具调用。
            request_id: 调用方给出的请求身份，用于幂等接纳。
            budget: 新Turn的资源预算；None时使用`Budget()`的默认值。
            trace_context: 上游Trace Context；None表示以当前上下文为父。

        Returns:
            新Turn终结或停在等待边界时的状态；`request_id`重复时为已有Turn的当前状态。

        Raises:
            KernelError: `runtime_closed`、入站保护拒绝、`thread_busy`、`turn_retry_not_latest`、
                `turn_not_retryable`、`retry_unsafe_effect`，或其他接纳与终结失败（见`run_turn`）。
            asyncio.CancelledError: 调用本方法的Task被取消；已接纳的Turn以`cancelled`终结。
        """
        self._ensure_open()
        if trace_context is not None:
            await self.validate_public_input(trace_context.model_dump(mode="json"))
        limits = budget or Budget()
        # 与`run_turn`相同：先登记取消令牌与当前Task，再接纳。
        turn_id = new_id()
        token = CancelToken()
        task = asyncio.current_task()
        assert task is not None
        self._active[turn_id] = (thread_id, token, task)
        try:
            with self._services.telemetry.operation(
                "retry",
                thread_id=thread_id,
                turn_id=turn_id,
                trace_context=trace_context,
            ) as operation:
                turn, accepted = await self._accept(
                    thread_id,
                    turn_id,
                    RETRY_INSTRUCTIONS,
                    request_id,
                    limits,
                    self._services.telemetry.trace_context() or trace_context,
                    retry_of_turn_id=source_turn_id,
                )
                operation.bind_turn(turn.turn_id)
                result = await self._continue(thread_id, turn.turn_id, token) if accepted else turn
                result = await self._settle_automatic_approvals(
                    thread_id, turn.turn_id, token, result
                )
                operation.finish(result.status.value, result.error)
                return result
        except asyncio.CancelledError:
            # 宿主收回了调用方Task：重读持久事实，已接纳且仍活跃的Turn以`cancelled`终结。
            await self._cancel_task(thread_id, turn_id)
            raise
        finally:
            self._active.pop(turn_id, None)

    async def accept_retry_turn(
        self,
        thread_id: UUID,
        source_turn_id: UUID,
        *,
        request_id: str,
        budget: Budget | None = None,
        trace_context: TraceContext | None = None,
    ) -> Turn:
        """只提交Retry Turn接受边界；执行由显式resume继续。

        与`accept_turn`相同地以`deferred`方式接纳，用户消息是`RETRY_INSTRUCTIONS`，并核对来源
        Turn可以重试。

        Args:
            thread_id: 来源Turn所在的Thread。
            source_turn_id: 要重试的来源Turn，条件见`retry_turn`。
            request_id: 调用方给出的请求身份；新Turn的ID由Thread与它确定性派生（命名空间
                `harnessix.turn-retry/v1`，与普通Turn不同）。
            budget: 新Turn的资源预算；None时使用`Budget()`的默认值。
            trace_context: 随`TurnStarted`持久化的Trace Context；None表示不记录。

        Returns:
            新接纳的`accepted` Turn；`request_id`重复时为已有Turn的当前状态。

        Raises:
            KernelError: `runtime_closed`、`thread_busy`、`turn_retry_not_latest`、
                `turn_not_retryable`、`retry_unsafe_effect`，或其他接纳失败（见`_accept`）。
        """

        self._ensure_open()
        turn_id = uuid5(thread_id, f"harnessix.turn-retry/v1:{request_id}")
        turn, _ = await self._accept(
            thread_id,
            turn_id,
            RETRY_INSTRUCTIONS,
            request_id,
            budget or Budget(),
            trace_context,
            retry_of_turn_id=source_turn_id,
            execution_mode="deferred",
        )
        return turn

    async def resume_turn(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """显式续跑一个停在持久边界的Turn，直到它终结或再次停在等待边界。

        App Server在`accept_turn`、`accept_retry_turn`之后的后台任务中调用它，客户端答复提问
        或审批之后也经它继续。续跑的步骤见`_resume_turn`。

        调用本方法的Task被取消（`asyncio.CancelledError`）时：若Turn没有登记在`_active`中（取消
        在开始执行之前到达，或执行已经结束），只对仍停在`accepted`的Turn提交`cancelled`终态，
        否则它会一直停在`accepted`；正由其他任务执行的Turn、停在等待审批或提问的Turn保持原状。
        随后原样抛出取消。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要续跑的Turn。

        Returns:
            终结的Turn，或停在`waiting_input`、`waiting_approval`的Turn；Turn已经终结时原样返回。

        Raises:
            KernelError: 见`_resume_turn`。
            asyncio.CancelledError: 调用本方法的Task被取消。
        """
        try:
            return await self._resume_turn(thread_id, turn_id)
        except asyncio.CancelledError:
            # 取消可能在开始执行之前到达（取锁、读取Thread期间）。尚未开始的Turn同样提交确定性的
            # 取消终态，否则它停在accepted（宿主关闭的宽限期很短时复现）。正在由其他任务执行的Turn、
            # 等待审批或提问的Turn保持原状。
            if turn_id not in self._active:
                await self._cancel_task(thread_id, turn_id, only_accepted=True)
            raise

    async def _resume_turn(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """在Thread锁内核对Turn可以续跑并登记为正在执行，然后驱动它，直到等待边界或终态。

        步骤：
        1. 在Thread锁内：已终结的Turn原样返回；等待0.5时期Process Action审批的Turn拒绝续跑
           （`require_no_legacy_process_approval`）；未过期的`waiting_input`原样返回；其余状态按
           `require_resumable_turn`核对；未过期时核对Turn不在执行中，并登记取消令牌与当前Task。
        2. 停在等待边界且已超过时间预算时（`overdue_wait`），以`time_budget_exceeded`终结Turn。
        3. 否则在`turn`遥测区间内：补做崩溃前未落盘的系统审批（`_auto_approve`），续跑Turn
           （`resume_after_approval`→`_continue`），再处理续跑中出现的可由宿主决定的审批。
        4. 无论成败，从正在执行的Turn表中移除该Turn。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要续跑的Turn。

        Returns:
            Turn已终结时原样返回；停在未过期的`waiting_input`时原样返回；超时终结时返回`failed`
            的Turn；否则返回续跑之后终结或停在等待边界的Turn。

        Raises:
            KernelError: `runtime_closed`、`turn_not_found`、`legacy_process_state_archived`、
                `turn_not_resumable`、`turn_busy`（同一Turn已在本Runtime中执行）；续跑中的错误由
                `_continue`落为终态，终结或宿主应答器提交决定本身失败时原样抛出。
        """
        self._ensure_open()
        # 本次续跑专用的取消令牌；只有通过第 1 步的核对后才登记到`_active`。
        token = CancelToken()
        task = asyncio.current_task()
        assert task is not None
        # 第 1 步：核对与登记在同一把锁内完成，两个并发续跑只有一个能登记为执行方。
        async with self._lock(thread_id):
            turn = get_turn(await self.store.get_thread(thread_id), turn_id)
            if turn.status in TERMINAL_TURNS:
                return turn
            require_no_legacy_process_approval(turn)
            expire_waiting_input = overdue_wait(turn)  # 含审批过期后的续跑（Beta Issue #39）
            if turn.status == TurnStatus.WAITING_INPUT and not expire_waiting_input:
                return turn
            require_resumable_turn(turn, expire_waiting_input)
            if not expire_waiting_input and turn_id in self._active:
                raise KernelError("turn_busy", "Turn 已在执行")
            if not expire_waiting_input:
                self._active[turn_id] = (thread_id, token, task)
        # 第 2 步：终结在锁外进行，`TurnFinisher.finish`自己取同一把锁（锁不可重入）。
        if expire_waiting_input:
            return await self._fail_for_time_budget(thread_id, turn_id)
        # 第 3 步在`turn`遥测区间内续跑；第 4 步在`finally`中移除登记，异常与取消时同样执行。
        try:
            with self._services.telemetry.operation(
                "turn",
                thread_id=thread_id,
                turn_id=turn_id,
                trace_context=turn.trace_context,
            ) as operation:
                # 恢复路径：审批请求已落盘、系统决定尚未落盘时崩溃，重启后在这里补批。
                await self._auto_approve(thread_id, turn_id)
                result = await resume_after_approval(
                    self._services.trusted_actions,
                    thread_id,
                    turn_id,
                    token,
                    self._continue,
                )
                result = await self._settle_automatic_approvals(thread_id, turn_id, token, result)
                operation.finish(result.status.value, result.error)
                return result
        finally:
            self._active.pop(turn_id, None)

    async def _settle_automatic_approvals(
        self, thread_id: UUID, turn_id: UUID, token: CancelToken, result: Turn
    ) -> Turn:
        """执行停在可由宿主决定的审批时，当场批准并继续；其余审批照常交给人工。

        循环：Turn停在`waiting_approval`且`_auto_approve`提交了决定时，续跑Turn
        （`resume_after_approval`）并检查新的结果；Turn不再等待审批，或应答器不决定（没有
        应答器、审批不是仍待决定的Trusted Action审批、应答器返回None）时结束。调用方不得持有
        该Thread的锁。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 刚执行或续跑过的Turn。
            token: 本次执行的取消令牌，续跑时沿用。
            result: 执行或续跑得到的Turn。

        Returns:
            不再能由宿主当场决定时的Turn；`result`不在等待审批时原样返回。

        Raises:
            KernelError: 读取Turn失败，或提交决定失败（`approval_conflict`、`approval_closed`
                除外，见`_auto_approve`）；续跑中的错误见`_continue`。
        """

        while result.status == TurnStatus.WAITING_APPROVAL and await self._auto_approve(
            thread_id, turn_id
        ):
            result = await resume_after_approval(
                self._services.trusted_actions, thread_id, turn_id, token, self._continue
            )
        return result

    async def _auto_approve(self, thread_id: UUID, turn_id: UUID) -> bool:
        """当前待批审批由宿主应答器认可时，经公开审批入口落盘决定；调用时不得持有Thread锁。

        流程：
        1. 没有宿主应答器时返回False。
        2. 读取Turn；只有Turn停在`waiting_approval`、第一个待执行调用的审批Item仍是`started`、
           且审批内容是Trusted Action审批时才继续，否则返回False。
        3. 应答器返回None（交给人工）时返回False；否则以审批记录的ID与请求指纹调用
           `reply_approval`提交决定。人工恰好先作出决定（`approval_conflict`或
           `approval_closed`）时以已落盘的决定为准，同样返回True。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要检查是否停在审批的Turn。

        Returns:
            提交了决定，或审批已被他人决定时为True；没有可由宿主决定的审批时为False。

        Raises:
            KernelError: 读取Turn失败，或`reply_approval`以其他错误码拒绝。
        """

        if self._approval_responder is None:
            return False
        turn = get_turn(await self.store.get_thread(thread_id), turn_id)
        calls = pending_calls(turn)
        item = approval_for(turn, calls[0]) if calls else None
        if (
            turn.status != TurnStatus.WAITING_APPROVAL
            or item is None
            or item.status != ItemStatus.STARTED
            or not isinstance(item.content, TrustedActionApprovalRequestContent)
        ):
            return False
        decision = self._approval_responder(item.content)
        if decision is None:
            return False
        try:
            await self.reply_approval(
                thread_id,
                turn_id,
                item.content.approval_id,
                fingerprint=item.content.request_fingerprint,
                decision=decision,
            )
        except KernelError as error:
            # 人工恰好先作出决定时，以已落盘的决定为准继续推进。
            if error.code not in {"approval_conflict", "approval_closed"}:
                raise
        return True

    async def _cancel_task(
        self, thread_id: UUID, turn_id: UUID, *, only_accepted: bool = False
    ) -> None:
        """在调用方Task已被取消之后，把被收回的Turn确定地落为`cancelled`终态。

        调用方刚捕获`asyncio.CancelledError`，随后还要把它原样抛出。落账在新建的Task中执行
        （`_settle_cancel_task`），用`asyncio.shield`等待：调用方Task再次被取消时，落账Task不随之
        取消，而是由`_drain`等到它真正结束，再把取消抛出。这样Turn不会停在`cancelling`或活跃
        状态，下一个续跑或启动恢复也不必猜测。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 被收回的Turn。
            only_accepted: 为True时只处理仍停在`accepted`的Turn（`resume_turn`在开始执行之前
                被取消的情形）；为False时处理任何仍活跃的Turn。

        Raises:
            KernelError: 落账失败（见`_settle_cancel_task`）。
            asyncio.CancelledError: 等待落账期间调用方Task再次被取消；落账已经结束。
        """
        settling = asyncio.create_task(self._settle_cancel_task(thread_id, turn_id, only_accepted))
        try:
            await asyncio.shield(settling)
        except asyncio.CancelledError:
            await _drain(settling)
            raise

    async def _settle_cancel_task(
        self, thread_id: UUID, turn_id: UUID, only_accepted: bool
    ) -> None:
        """重读持久事实，Turn仍是Thread的活跃Turn时记录取消意图并以`cancelled`终结。

        流程：
        1. 读取Thread；`only_accepted`为True而Turn不在`accepted`时不做任何事。
        2. Turn不是Thread的活跃Turn（接纳事务没有提交，或Turn已经终结）时不做任何事。
        3. 先提交`cancelling`（`_record_cancel`），再以`cancelled`终结，失败码`cancelled`，消息
           “调用方任务取消”，与用户取消的消息区分。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 被收回的Turn。
            only_accepted: 见`_cancel_task`。

        Raises:
            KernelError: 读取Thread、提交取消意图或终结失败；Turn停在失败前已提交的状态。
        """
        thread = await self.store.get_thread(thread_id)
        if only_accepted and get_turn(thread, turn_id).status != TurnStatus.ACCEPTED:
            return
        if thread.active_turn_id == turn_id:
            await self._record_cancel(thread_id, turn_id)
            await self._finisher.finish(
                thread_id,
                turn_id,
                TurnStatus.CANCELLED,
                AgentFailure(code="cancelled", message="调用方任务取消"),
            )

    async def _continue(self, thread_id: UUID, turn_id: UUID, token: CancelToken) -> Turn:
        """在Turn剩余的时间预算内驱动Turn循环，并把循环的每种结局落为持久状态。

        流程：
        1. 读取Turn，计算剩余的墙钟秒数（`remaining_seconds`）；已经用完时按超时处理。
        2. Turn仍在`accepted`（第一次驱动）时经过`runtime.after_turn_started`故障注入点。
        3. 在`asyncio.timeout(剩余秒数)`之内：第一次驱动时先发布会话基线的开场说明，再执行
           `_drive`；`_drive`返回后再检查一次取消令牌。

        结局与去向：
        - `_drive`正常返回且令牌未置位：返回它给出的Turn（终态或等待边界）。
        - 用户取消（`TurnCancelled`）：提交`cancelling`后以`cancelled`终结，消息“用户取消了当前
          Turn”。
        - 宿主收回调用方Task（`asyncio.CancelledError`）：经`_cancel_task`以`cancelled`终结
          （“调用方任务取消”），然后原样抛出取消。
        - 超出时间预算（`TimeoutError`）：以`failed`（`time_budget_exceeded`）终结。
        - 其他异常：令牌已置位时按用户取消处理（用户已经请求取消，之后出现的任何失败都归为
          取消）；否则以`failed`终结，`KernelError`保留其错误码与消息，其他异常记为
          `runtime_error`，原始异常文字不写入Session。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要驱动的Turn。
            token: 本次执行的取消令牌，由调用方登记在`_active`中。

        Returns:
            终结的Turn，或停在等待边界（提问、审批）的Turn。

        Raises:
            KernelError: 终结Turn本身失败（核对待结算效果或提交失败）。
            asyncio.CancelledError: 调用方Task被取消；Turn已落为`cancelled`。
        """
        try:
            # 第 1 步：时间预算从Turn创建时起算，暂停与重启都不重置；用完时不再进入循环。
            turn = get_turn(await self.store.get_thread(thread_id), turn_id)
            remaining = remaining_seconds(turn)
            if remaining <= 0:
                raise TimeoutError
            if turn.status == TurnStatus.ACCEPTED:
                self._services.fault("runtime.after_turn_started")
            # 第 3 步：超时到达时`asyncio.timeout`取消循环中正在等待的操作，并在退出时改抛
            # `TimeoutError`，由下面的分支落为`time_budget_exceeded`。
            async with asyncio.timeout(remaining):
                if turn.status == TurnStatus.ACCEPTED:
                    await self._notices.publish_session_baseline_notice(
                        baseline_announcement, thread_id, turn_id, token
                    )
                result = await self._drive(thread_id, turn_id, token)
                # 循环返回与取消同时发生时以取消为准：停在等待边界的Turn也随之取消。
                token.checkpoint()
                return result
        except TurnCancelled:
            await self._record_cancel(thread_id, turn_id)
            return await self._finisher.finish(
                thread_id,
                turn_id,
                TurnStatus.CANCELLED,
                AgentFailure(code="cancelled", message="用户取消了当前 Turn"),
            )
        except asyncio.CancelledError:
            # 父Task被取消是宿主收回任务，不是用户取消；落账之后必须继续向上传播取消。
            await self._cancel_task(thread_id, turn_id)
            raise
        except TimeoutError:
            return await self._fail_for_time_budget(thread_id, turn_id)
        except Exception as exc:
            if token.cancelled:
                await self._record_cancel(thread_id, turn_id)
                return await self._finisher.finish(
                    thread_id,
                    turn_id,
                    TurnStatus.CANCELLED,
                    AgentFailure(code="cancelled", message="用户取消了当前 Turn"),
                )
            # 第三方异常的原文、请求头与SDK对象不得进入Session，只记录稳定的公开错误码。
            failure = (
                exc.to_failure()
                if isinstance(exc, KernelError)
                else AgentFailure(
                    code="runtime_error", message="Runtime 执行失败；原始异常未持久化"
                )
            )
            return await self._finisher.finish(thread_id, turn_id, TurnStatus.FAILED, failure)

    async def _record_cancel(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """在Thread锁内提交取消意图：把Turn迁移到`cancelling`；已终结或已在取消中时不写入。

        取消意图先于通知执行方落账（`docs/modules/agent.md`第14节），进程在两者之间退出时，
        持久事实仍显示用户请求过取消。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要取消的Turn。

        Returns:
            提交后的Turn；Turn已是终态或`cancelling`时为当前状态。

        Raises:
            KernelError: `turn_not_found`，或CAS提交失败。
        """
        async with self._lock(thread_id):
            thread = await self.store.get_thread(thread_id)
            turn = get_turn(thread, turn_id)
            if turn.status in TERMINAL_TURNS or turn.status == TurnStatus.CANCELLING:
                return turn
            updated = await self.store.append(
                thread_id,
                [
                    EventDraft(
                        turn_id=turn_id, payload=TurnStateChanged(status=TurnStatus.CANCELLING)
                    )
                ],
                expected_sequence=thread.sequence,
            )
            return get_turn(updated, turn_id)

    async def cancel(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """用户取消一个Turn：先持久化取消意图，再通知正在执行它的Task，或直接终结暂停的Turn。

        在`cancel`遥测区间内执行`_cancel`，步骤与各情况的返回值见该方法。重复取消读取已有
        状态，不重复写入。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要取消的Turn。

        Returns:
            正在本Runtime执行的Turn返回`cancelling`状态（终态由执行方随后提交）；暂停的Turn
            返回`cancelled`；已经终结的Turn原样返回。

        Raises:
            KernelError: `runtime_closed`、`turn_not_found`，或提交失败。
        """
        self._ensure_open()
        turn = get_turn(await self.store.get_thread(thread_id), turn_id)
        with self._services.telemetry.operation(
            "cancel",
            thread_id=thread_id,
            turn_id=turn_id,
            trace_context=turn.trace_context,
        ) as operation:
            result = await self._cancel(thread_id, turn_id)
            operation.finish(result.status.value, result.error)
            return result

    async def steer_turn(
        self,
        thread_id: UUID,
        turn_id: UUID,
        text: str,
        *,
        request_id: str,
    ) -> Turn:
        """把用户补充输入原子追加到当前Turn；不创建新Turn或取消当前Provider。

        流程：
        1. 校验`request_id`长度为 1 至 256、`text`长度为 1 至 1000000（两者都按Unicode字符数
           计），并做入站保护检查。
        2. 由Turn与`request_id`派生用户消息Item的ID，同一请求总是同一个Item。
        3. 在Thread锁内读取Turn：Turn不在可接受Steering的状态（`finalizing`、`cancelling`或
           终态）时拒绝；同一Item已存在时，内容相同则原样返回（幂等），不同则拒绝。
        4. 以CAS在同一事务中追加该用户消息Item的开始与完成事件。

        本方法不唤醒、不打断正在执行的Turn：执行中的Turn在下一个模型步骤边界看到这条消息
        （`ModelStepCloser.close_model_step`据此重入，见`docs/modules/agent.md`第13.3节）；停在
        等待边界的Turn在续跑后看到它。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 接收Steering的Turn。
            text: 用户补充输入的正文。
            request_id: 调用方给出的请求身份，用于幂等追加。

        Returns:
            追加之后的Turn；重复请求时为当前Turn。

        Raises:
            KernelError: `runtime_closed`、`steering_invalid`（长度不合法）、入站保护拒绝、
                `turn_not_found`、`steering_closed`、`steering_conflict`，或CAS提交失败。
        """

        self._ensure_open()
        if not request_id or len(request_id) > 256:
            raise KernelError("steering_invalid", "Steering request_id长度必须为1到256")
        if not text or len(text) > 1_000_000:
            raise KernelError("steering_invalid", "Steering正文长度必须为1到1000000")
        await self.validate_public_input({"text": text, "request_id": request_id})
        content = TextContent(kind="user_message", text=text)
        item_id = uuid5(turn_id, f"harnessix.turn-steering/v1:{request_id}")
        # 第 3、4 步在同一把锁内：状态判断与追加之间Turn不会被本Runtime的其他命令改变。
        async with self._lock(thread_id):
            thread = await self.store.get_thread(thread_id)
            turn = get_turn(thread, turn_id)
            if turn.status not in {
                TurnStatus.ACCEPTED,
                TurnStatus.PREPARING_CONTEXT,
                TurnStatus.CALLING_MODEL,
                TurnStatus.EXECUTING_TOOLS,
                TurnStatus.WAITING_APPROVAL,
                TurnStatus.WAITING_ACTION,
                TurnStatus.WAITING_INPUT,
            }:
                raise KernelError("steering_closed", "Turn已经关闭，不再接受Steering")
            existing = next((item for item in turn.items if item.item_id == item_id), None)
            if existing is not None:
                if existing.status != ItemStatus.COMPLETED or existing.content != content:
                    raise KernelError("steering_conflict", "Steering身份已经绑定其他输入")
                return turn
            updated = await self.store.append(
                thread_id,
                [
                    EventDraft(
                        turn_id=turn_id,
                        payload=ItemStarted(item_id=item_id, content=content),
                    ),
                    EventDraft(
                        turn_id=turn_id,
                        payload=ItemFinished(
                            item_id=item_id,
                            content=content,
                            status=ItemStatus.COMPLETED,
                        ),
                    ),
                ],
                expected_sequence=thread.sequence,
            )
            return get_turn(updated, turn_id)

    async def reply_question(
        self,
        thread_id: UUID,
        turn_id: UUID,
        question_id: UUID,
        *,
        answer: str,
    ) -> Turn:
        """把Question、Answer和ask_user Tool Result按同一Session事务结算。

        流程：
        1. 核对Runtime启用了提问能力，`answer`长度为 1 至 4000 个Unicode字符，并做入站保护检查。
        2. 在Thread锁内：找到提问；已有回答时，回答相同则原样返回（幂等），不同则拒绝。
        3. 核对提问仍可回答（`require_answerable_question`）与`ask_user`工具契约未变。
        4. 以CAS在同一事务中追加回答Item、Turn从`waiting_input`回到`executing_tools`、`ask_user`
           调用的Tool Result（`question_answer_events`）。

        本方法不继续驱动Turn；之后由调用方以`resume_turn`续跑。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 停在`waiting_input`的Turn。
            question_id: 要回答的提问Item的ID。
            answer: 用户的回答原文。

        Returns:
            结算之后的Turn（处于`executing_tools`）；重复回答时为当前Turn。

        Raises:
            KernelError: `runtime_closed`、`question_not_enabled`、`question_answer_invalid`、
                入站保护拒绝、`turn_not_found`、`question_not_found`、`question_conflict`、
                `question_closed`、`question_expired`、`question_mismatch`、
                `tool_contract_changed`，或CAS提交失败。
        """

        self._ensure_open()
        if not self._services.options.questions_enabled:
            raise KernelError("question_not_enabled", "当前Runtime未启用提问能力")
        if not answer or len(answer) > 4000:
            raise KernelError("question_answer_invalid", "提问回答长度必须为1到4000")
        await self.validate_public_input({"answer": answer})
        async with self._lock(thread_id):
            thread = await self.store.get_thread(thread_id)
            turn = get_turn(thread, turn_id)
            question_item = find_question(turn, question_id)
            existing = find_question_answer(turn, question_id)
            if existing is not None:
                if existing.answer != answer:
                    raise KernelError("question_conflict", "提问已经绑定其他回答")
                return turn
            call = require_answerable_question(turn, question_item)
            self._services.catalog.validate_contract(call)
            updated = await self.store.append(
                thread_id,
                question_answer_events(turn_id, question_id, call.call_id, answer),
                expected_sequence=thread.sequence,
            )
            return get_turn(updated, turn_id)

    async def _cancel(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """执行用户取消：提交取消意图，再按Turn是否正在本Runtime执行决定由谁提交终态。

        流程：
        1. 提交`cancelling`（`_record_cancel`）；Turn已终结时不写入。
        2. Turn登记在`_active`中（正在本Runtime执行）时置位它的取消令牌：执行方在下一个检查点
           抛出`TurnCancelled`，由`_continue`以`cancelled`终结；本方法不等待，直接返回
           `cancelling`的Turn。
        3. 否则Turn处于暂停（`accepted`、等待审批或提问等边界），没有执行方，由本方法以
           `cancelled`终结，消息“用户取消了暂停的 Turn”。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要取消的Turn。

        Returns:
            见`cancel`。

        Raises:
            KernelError: `runtime_closed`、`turn_not_found`，或提交、终结失败。
        """
        self._ensure_open()
        turn = await self._record_cancel(thread_id, turn_id)
        active = self._active.get(turn_id)
        if active is not None:
            # 只置位令牌，不取消执行Task：用户取消与宿主收回任务是两种取消，不能混同；执行方
            # 据此以“用户取消了当前 Turn”终结。
            active[1].cancel()
        elif turn.status not in TERMINAL_TURNS:
            return await self._finisher.finish(
                thread_id,
                turn_id,
                TurnStatus.CANCELLED,
                AgentFailure(code="cancelled", message="用户取消了暂停的 Turn"),
            )
        return turn

    async def reply_approval(
        self,
        thread_id: UUID,
        turn_id: UUID,
        approval_id: UUID,
        *,
        fingerprint: str,
        decision: ApprovalDecision,
    ) -> Turn:
        """答复一个审批请求：核对身份与请求指纹后持久化唯一决定。

        流程：
        1. 把`decision`经JSON往返重新校验，得到与调用方对象无关的独立副本；对指纹与决定做入站
           保护检查。
        2. 读取Turn以取得Trace Context，在`approval`遥测区间内执行`_reply_approval`，以决定的
           结论（批准或拒绝）结束遥测。

        本方法只记录决定，不继续执行被审批的调用；之后由调用方以`resume_turn`续跑（宿主应答器
        的决定由`_settle_automatic_approvals`续跑）。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 停在`waiting_approval`的Turn。
            approval_id: 审批请求的ID。
            fingerprint: 审批请求的请求指纹，必须与持久的审批请求一致，绑定这一次具体请求。
            decision: 用户或宿主应答器给出的决定（结论、决定者、原因）。

        Returns:
            记录决定之后的Turn；同一决定重复提交时为当前Turn。

        Raises:
            KernelError: `runtime_closed`、入站保护拒绝、`turn_not_found`，以及
                `_reply_approval`列出的错误码。
        """
        self._ensure_open()
        decision = ApprovalDecision.model_validate_json(decision.model_dump_json())
        await self.validate_public_input(
            {"fingerprint": fingerprint, "decision": decision.model_dump(mode="json")}
        )
        turn = get_turn(await self.store.get_thread(thread_id), turn_id)
        with self._services.telemetry.operation(
            "approval",
            thread_id=thread_id,
            turn_id=turn_id,
            trace_context=turn.trace_context,
        ) as operation:
            result = await self._reply_approval(
                thread_id,
                turn_id,
                approval_id,
                fingerprint=fingerprint,
                decision=decision,
            )
            operation.finish(decision.outcome.value)
            return result

    async def _reply_approval(
        self,
        thread_id: UUID,
        turn_id: UUID,
        approval_id: UUID,
        *,
        fingerprint: str,
        decision: ApprovalDecision,
    ) -> Turn:
        """核对审批身份和请求指纹后持久化唯一决定，再恢复或终止对应执行流。

        步骤（全部在Thread锁内）：
        1. 找到审批（`find_approval`）并核对请求指纹；同一决定已经落账时原样返回Turn（重复答复）。
        2. 核对审批仍可决定（`require_open_approval`）与工具契约。
        3. Trusted Action的审批交给其协调器记录决定（`record_trusted_action_decision`），返回它
           给出的Turn。
        4. 其余审批：核对内核能直接记录（`require_decidable_by_kernel`），经过
           `runtime.before_approval_decision`故障注入点后以CAS提交审批Item的结束事件（附决定），
           再经过`runtime.after_approval_decision`。

        第 1、2 步与第 4 步的核对失败时不写入事件，Turn保持`waiting_approval`。Trusted Action
        审批的记录失败语义见`record_trusted_action_decision`。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 停在`waiting_approval`的Turn。
            approval_id: 审批请求的ID。
            fingerprint: 调用方给出的请求指纹，必须等于审批请求记录的`request_fingerprint`。
            decision: 已经重新校验的决定副本（见`reply_approval`）。

        Returns:
            记录决定之后的Turn；同一决定已经落账时为当前Turn。

        Raises:
            KernelError: `runtime_closed`、`turn_not_found`、`approval_not_found`、
                `approval_mismatch`、`approval_conflict`（已记录不同的决定）、`approval_closed`、
                `approval_expired`、`legacy_process_state_archived`、`trusted_action_not_enabled`、
                `patch_not_enabled`、`patch_batch_not_enabled`、`tool_contract_changed`，或提交
                失败。
        """
        self._ensure_open()
        async with self._lock(thread_id):
            thread = await self.store.get_thread(thread_id)
            turn = get_turn(thread, turn_id)
            # 第 1 步：审批ID与请求指纹共同绑定当次请求，任一不符都不能记录决定。
            item, content = find_approval(turn, approval_id)
            if fingerprint != content.request_fingerprint:
                raise KernelError("approval_mismatch", "审批指纹不匹配")
            if approval_was_decided(content, decision):
                return turn
            call = require_open_approval(thread, turn, item, content)
            self._services.catalog.validate_contract(call)
            trusted_result = await record_trusted_action_decision(
                self._services.trusted_actions, thread, turn, call, item.item_id, content, decision
            )
            if trusted_result is not None:
                return trusted_result
            require_decidable_by_kernel(content)
            record = ApprovalRecord(
                **decision.model_dump(),
                request_fingerprint=fingerprint,
                decided_at=utc_now(),
            )
            self._services.fault("runtime.before_approval_decision")
            updated = await self.store.append(
                thread_id,
                [
                    EventDraft(
                        turn_id=turn_id,
                        occurred_at=record.decided_at,
                        payload=ItemFinished(
                            item_id=item.item_id,
                            status=ItemStatus.COMPLETED,
                            content=content.model_copy(update={"decision": record}),
                        ),
                    )
                ],
                expected_sequence=thread.sequence,
            )
            self._services.fault("runtime.after_approval_decision")
            return get_turn(updated, turn_id)

    async def _drive(self, thread_id: UUID, turn_id: UUID, token: CancelToken) -> Turn:
        """推进单个Turn的Context、模型与Tool循环，直到等待外部输入或进入终态。

        每一轮循环的步骤（Turn停在`waiting_approval`时跳过第 1 至 6 步，直接执行第 7 步）：
        1. 进入`preparing_context`并核对步数、Token预算与付费请求额度（`_begin_model_step`）。
        2. 补记到期的宿主请求说明（`HostNoticePublisher.append_request_notes`）。
        3. 准备并冻结本步的模型历史，必要时先压缩（`_prepare_model_history`）。
        4. 选出本步向模型展示的工具，准备Context并组装正式请求、提交`calling_model`
           （`ModelRequestBuilder.build_step_request`）。
        5. 采样（`ModelSampler.sample`）。Provider报告`provider_context_overflow`且启用了自动压缩
           时，Turn回到`preparing_context`（`_reenter_after_overflow`），下一轮先做被动压缩。
        6. 本步没有工具调用时关闭这一步（`_close_tool_less_step`）：Turn完成则返回，否则进入下一轮；
           有工具调用时提交`executing_tools`。
        7. 执行待执行调用（`ToolCallExecutor.execute_calls`）；Turn停在提问或审批的等待边界时返回该
           Turn，否则补记工具步骤说明后进入下一轮。

        每一步之前与关键提交之前检查取消令牌。任一步抛出的错误都不在这里处理，而由调用方
        （`AgentRuntime._continue`）终结Turn。

        预算检查：采样之后Provider报告的Turn累计用量（Provider报告的Token数）超过
        `Budget.max_tokens`时以`budget_exceeded`失败；用量恰好等于上限时，没有工具调用的一步仍可
        正常关闭，有工具调用时不再调度工具，同样以`budget_exceeded`失败。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要推进的Turn：新接纳的Turn，或已通过续跑核对（`require_resumable_turn`）
                的Turn。
            token: 本次执行的取消令牌。

        Returns:
            停在等待边界（提问、审批）的Turn，或已经终结的Turn。

        Raises:
            KernelError: `budget_exceeded`（步数或Token预算耗尽、未知用量策略拒绝继续，或Overflow
                之后没有剩余预算）；`provider_context_overflow`（没有启用自动压缩时）；以及各
                协作者抛出的错误：Context准备、压缩、Artifact核对、Provider输出不合契约、工具
                执行与结果核对失败。
            TurnCancelled: 循环期间Turn被取消。
        """
        # 上一轮Provider报告了Context Overflow、本轮必须先做被动压缩时为True。
        reactive_compaction_required = False
        while True:
            token.checkpoint()
            thread = await self.store.get_thread(thread_id)
            turn = get_turn(thread, turn_id)
            # 停在`waiting_approval`时跳过采样，直接回到工具执行，由执行器消费审批决定。
            if turn.status != TurnStatus.WAITING_APPROVAL:
                # 第 1、2 步：进入`preparing_context`并核对预算，补记到期的请求说明。
                turn = await self._begin_model_step(thread_id, turn)
                # 本轮的模型步骤号，从 1 开始：已完成的模型步骤数加 1。
                model_step = turn.model_steps + 1
                await self._notices.append_request_notes(thread_id, turn)
                # 第 3 步：冻结本步的模型历史；之后Session再变化（例如Steering）也不影响本步请求。
                thread, history, reactive_compaction_required = await self._prepare_model_history(
                    thread_id, turn_id, model_step, token, reactive_compaction_required
                )
                turn = get_turn(thread, turn_id)
                token.checkpoint()
                # 第 4 步：选出工具并组装请求；返回时Turn已经提交`calling_model`。
                step_inputs = ModelStepInputs(
                    model_step=model_step,
                    history=history,
                    tool_selection=self._services.catalog.model_tools_for_turn(turn),
                )
                # `input_token_upper_bound`是正式请求的输入 Token 上界，口径见
                # `agent.model_input_budget`：Provider实现了估算端口时是Provider给出的上界，
                # 否则是内核算出的上界（请求文本的UTF-8字节数，或锚点尝试的真实输入Token数加
                # 新增部分的字节数）。
                request, input_token_upper_bound = await self._request_builder.build_step_request(
                    thread, turn, step_inputs, token
                )
                # 第 5 步：采样；只有Context Overflow且启用了自动压缩时才重入，其余错误直接上抛。
                try:
                    recovery = await self._sampler.sample(
                        request,
                        token,
                        input_token_upper_bound,
                        exclusive_tool_groups=step_inputs.tool_selection.exclusive_tool_groups,
                    )
                except KernelError as error:
                    if (
                        error.code != "provider_context_overflow"
                        or self._services.compaction is None
                    ):
                        raise
                    await self._reenter_after_overflow(thread_id, turn_id)
                    reactive_compaction_required = True
                    continue
                # 第 6 步：重读采样落账后的Turn，先核对用量，再按有无待执行调用分流。
                turn = get_turn(await self.store.get_thread(thread_id), turn_id)
                calls = pending_calls(turn)
                if turn.usage.total_tokens > turn.budget.max_tokens:
                    raise KernelError("budget_exceeded", "Provider 报告的 Token 用量超过预算")
                if not calls:
                    finished = await self._close_tool_less_step(
                        thread_id, turn_id, request, recovery, token
                    )
                    if finished is None:
                        continue
                    return finished
                if turn.usage.total_tokens >= turn.budget.max_tokens:
                    raise KernelError("budget_exceeded", "Token 预算耗尽，停止调度工具")
                token.checkpoint()
                await self._services.transition_turn(thread_id, turn_id, TurnStatus.EXECUTING_TOOLS)
            # 第 7 步：执行待执行调用；停在提问或审批时返回，全部有结果时补记步骤说明后进入下一轮。
            waiting = await self._tool_executor.execute_calls(thread_id, turn_id, token)
            if waiting is not None:
                return waiting
            await self._notices.append_step_notice(thread_id, turn_id)

    async def _begin_model_step(self, thread_id: UUID, turn: Turn) -> Turn:
        """让Turn进入`preparing_context`，并核对还能开始一个新的模型步骤；返回最新的Turn。

        Turn已经处于`preparing_context`时不再提交状态迁移。随后核对：已用步数小于
        `Budget.max_steps`，且已记账Token（Provider报告的Token数）小于`Budget.max_tokens`；启用了
        自动压缩时，再按未知用量策略核对还能发起付费请求（`request_slots`）。

        状态迁移先于预算核对提交：预算耗尽时Turn停在`preparing_context`，由`_continue`以
        `failed`终结。

        Args:
            thread_id: Turn所在的Thread。
            turn: 本轮开始时读取的Turn。

        Returns:
            处于`preparing_context`的最新Turn。

        Raises:
            KernelError: `budget_exceeded`，步数或Token预算已经耗尽；付费请求额度耗尽；状态提交
                失败。
        """
        if turn.status != TurnStatus.PREPARING_CONTEXT:
            thread = await self._services.transition_turn(
                thread_id, turn.turn_id, TurnStatus.PREPARING_CONTEXT
            )
            turn = get_turn(thread, turn.turn_id)
        if (
            turn.model_steps >= turn.budget.max_steps
            or turn.usage.total_tokens >= turn.budget.max_tokens
        ):
            raise KernelError("budget_exceeded", "模型步骤或 Token 预算耗尽")
        if self._services.compaction is not None:
            self._services.options.unknown_usage.request_slots(turn)
        return turn

    async def _prepare_model_history(
        self,
        thread_id: UUID,
        turn_id: UUID,
        model_step: int,
        token: CancelToken,
        reactive_compaction_required: bool,
    ) -> tuple[Thread, tuple[Item, ...], bool]:
        """在一个`history`遥测区间内准备并提交第`model_step`步的模型历史，必要时先压缩。

        准备与压缩由`CompactionCoordinator.prepare_model_history`完成；本方法另外上报模型历史的
        检查记录。`reactive_compaction_required`为True时（上一轮Provider报告了Context Overflow），
        协调者先做一次被动压缩。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 正在准备模型步骤的Turn，处于`preparing_context`。
            model_step: 即将发起的模型步骤号，从 1 开始。
            token: 本次执行的取消令牌。
            reactive_compaction_required: 本步是否必须先做被动压缩。

        Returns:
            提交后的Thread、本步冻结的模型历史，以及下一轮是否仍需被动压缩。

        Raises:
            KernelError: 历史准备、压缩或Artifact核对失败。
            TurnCancelled: 准备期间Turn被取消。
        """
        with self._services.telemetry.operation(
            "history",
            thread_id=thread_id,
            turn_id=turn_id,
            step=model_step,
        ) as operation:
            prepared_step = await self._compaction_coordinator.prepare_model_history(
                thread_id,
                turn_id,
                model_step,
                token,
                reactive_compaction_required=reactive_compaction_required,
            )
            prepared_history = prepared_step.prepared
            self._services.telemetry.model_history(prepared_history.inspection)
            operation.finish("ok")
            return (
                prepared_step.thread,
                prepared_history.history,
                prepared_step.reactive_compaction_required,
            )

    async def _close_tool_less_step(
        self,
        thread_id: UUID,
        turn_id: UUID,
        request: ModelRequest,
        recovery: RecoverableReply | None,
        token: CancelToken,
    ) -> Turn | None:
        """关闭没有工具调用的一步：Turn完成时返回终结后的Turn，需要重入下一步时返回None。

        回复正常可用（`recovery`为None）时，先做会话基线的丢失复核（`baseline_loss_notice`）：发现
        改动丢失时补发的宿主说明使本步重入。随后由`ModelStepCloser.close_model_step`决定Turn进入
        `finalizing`还是回到`preparing_context`；进入`finalizing`时以`completed`终结Turn。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 本步没有待执行工具调用的Turn。
            request: 本步的正式模型请求，用来区分请求之后才到达的用户消息（Steering）。
            recovery: 采样判定的可恢复回复情况；回复正常可用时为None。
            token: 本次执行的取消令牌。

        Returns:
            Turn完成时为以`completed`请求终结后的Turn，实际终态由`TurnFinisher.finish`按持久
            事实修正；Turn回到`preparing_context`、需要进入下一轮时为None。

        Raises:
            KernelError: 基线复核、关闭步骤或终结失败。
            TurnCancelled: 复核期间Turn被取消。
        """
        token.checkpoint()
        if recovery is None:
            await self._notices.publish_session_baseline_notice(
                baseline_loss_notice, thread_id, turn_id, token
            )
        next_status = await self._step_closer.close_model_step(request, recovery=recovery)
        if next_status == TurnStatus.PREPARING_CONTEXT:
            return None
        return await self._finisher.finish(thread_id, turn_id, TurnStatus.COMPLETED, None)

    async def _reenter_after_overflow(self, thread_id: UUID, turn_id: UUID) -> None:
        """Provider报告Context Overflow之后让Turn回到`preparing_context`，下一轮先做被动压缩。

        只有还剩模型步数与Token预算时才重入；状态迁移的原因记为`context_overflow`。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 本步采样以`provider_context_overflow`失败的Turn。

        Raises:
            KernelError: `budget_exceeded`，已没有剩余模型步数或Token预算；或状态提交失败。
        """
        failed = get_turn(await self.store.get_thread(thread_id), turn_id)
        if (
            failed.model_steps >= failed.budget.max_steps
            or failed.usage.total_tokens >= failed.budget.max_tokens
        ):
            raise KernelError(
                "budget_exceeded",
                "Context Overflow后没有剩余模型步骤或Token预算",
            ) from None
        await self._services.transition_turn(
            thread_id,
            turn_id,
            TurnStatus.PREPARING_CONTEXT,
            reason="context_overflow",
        )

    async def inspect_context(
        self, thread_id: UUID, turn_id: UUID, *, model_step: int | None = None
    ) -> ContextInspectionRecord:
        """读取Turn的Context检查记录：指定模型步骤时取该步骤的，否则取最新一条。

        本方法只读Session，不取Thread锁，也不检查Runtime是否已经打开。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要查询的Turn。
            model_step: 模型步骤号；None表示不限步骤。同一步骤有多条记录时取最后一条。

        Returns:
            匹配记录中最后一条的深拷贝。

        Raises:
            KernelError: `thread_not_found`、`turn_not_found`，或`context_not_found`（Turn没有
                Context检查记录，或指定步骤没有）。
        """
        turn = get_turn(await self.store.get_thread(thread_id), turn_id)
        inspections = turn.context_inspections
        if model_step is not None:
            inspections = tuple(
                inspection for inspection in inspections if inspection.model_step == model_step
            )
        if not inspections:
            raise KernelError("context_not_found", "指定 Turn 或模型步骤没有 Context 检查记录")
        return inspections[-1].model_copy(deep=True)
