"""内核门面`AgentRuntime`：Thread与Turn的公共API入口；每个入口委托给一个生命周期协作者。

`AgentRuntime`协调Session CAS、Context、Provider、Tool、取消与恢复；全部持久状态只经Session端口
提交。本模块只保留公共方法的签名与合同说明：构造时由`runtime_assembly.assemble_runtime`校验参数并
建立全部协作者（清单见该模块与`docs/modules/agent.md`的“内核协作者划分”一节），此后每个公共方法
委托给其中一个。门面不保存调度状态：Thread锁表、正在执行的Turn表（取消令牌与所在Task）与增量
订阅者归`RuntimeState`，Turn循环归`TurnDriver`。

并发约定：同一Thread的状态命令在该Thread的`RuntimeThreadLock`内串行执行，锁不可重入；不同
Thread可以并行。用户取消（`CancelToken`，表现为`TurnCancelled`）与宿主收回任务（父
`asyncio.Task`被取消，表现为`asyncio.CancelledError`）是两种不同的取消，分别落为不同的失败消息。

本模块重新导出三个名字，导入方不必知道它们的定义位置：压缩摘要指令`SUMMARY_INSTRUCTIONS`（定义在
`compaction_runner`）与Retry指令`RETRY_INSTRUCTIONS`（定义在`turn_admission`），测试从这里导入它们
核对请求正文；宿主审批应答器的类型`ApprovalResponder`（定义在`ports`），产品组合从这里导入。
"""

from __future__ import annotations

from collections.abc import Callable
from types import TracebackType
from typing import Self
from uuid import UUID

from pydantic import JsonValue

from harnessix.agent.compaction_runner import SUMMARY_INSTRUCTIONS as SUMMARY_INSTRUCTIONS
from harnessix.agent.ports import ApprovalResponder as ApprovalResponder
from harnessix.agent.ports import (
    ModelToolView,
    ScopedToolRuntime,
    ToolRuntime,
    ToolStepNoticeSource,
    TrustedActionGateway,
)
from harnessix.agent.runtime_assembly import RuntimePorts, assemble_runtime
from harnessix.agent.runtime_options import RuntimeOptions
from harnessix.agent.session_baseline import WorkspaceChangeObserver
from harnessix.agent.turn_admission import RETRY_INSTRUCTIONS as RETRY_INSTRUCTIONS
from harnessix.artifacts.ports import (
    ArtifactAccessScope,
    ArtifactPublisher,
    ArtifactReferenceVerifier,
)
from harnessix.context.compaction_runtime_contracts import CompactionRuntimeConfig
from harnessix.context.contracts import ContextInspectionRecord
from harnessix.context.ports import AsyncContextPlanner, ContextPlanner
from harnessix.context.tool_result_contracts import ToolResultViewPolicy
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalDecision, TraceContext
from harnessix.domain.publication import PublicOutputProtection
from harnessix.models.contracts import ModelProvider
from harnessix.observability.core import Observability
from harnessix.session.ports import SessionStore
from harnessix.thread.models import Budget, ItemDelta, Thread, Turn
from harnessix.thread.reducer import get_turn


class AgentRuntime:
    """进程内 Kernel 宿主；不承担 CLI、模型 SDK、Shell 或 Sandbox 职责。

    职责：对外提供Thread与Turn的公共API（创建、Fork、归档Thread；接受、执行、重试、续跑、取消
    Turn；Steering；答复提问与审批）。本类是薄门面：`async with`的进入阶段取得Session的Runtime
    宿主身份并恢复上次进程留下的活跃Turn，退出阶段取消并回收仍在执行的Turn，这些工作与每个公共
    方法的实现都在`runtime_assembly`模块列出的协作者里。

    创建与使用：产品组合、App Server、SDK与测试构造本对象，必须在`async with AgentRuntime(...)`
    之内调用公共方法，否则以`runtime_closed`拒绝。一个Session数据库同一时刻只允许一个打开的
    Runtime（`SessionStore.runtime_owner`，冲突时为`runtime_busy`）。

    并发：所有方法都在创建它的事件循环里使用。同一Thread的状态命令在该Thread的
    `RuntimeThreadLock`内串行；锁不可重入，持锁时不得再调用会取同一把锁的方法。正在执行的Turn
    登记在`RuntimeState.active`中，`cancel`经其中的取消令牌通知执行方，关闭时逐个取消并等待它们
    结束。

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
        options: RuntimeOptions | None = None,
        scoped_tools: ScopedToolRuntime | None = None,
        trusted_actions: TrustedActionGateway | None = None,
        artifacts: ArtifactPublisher | None = None,
        public_output_protection: PublicOutputProtection | None = None,
        artifact_verifier: ArtifactReferenceVerifier | None = None,
        artifact_access: ArtifactAccessScope | None = None,
        on_delta: Callable[[ItemDelta], None] | None = None,
        observability: Observability | None = None,
        fault: Callable[[str], None] | None = None,
        context: ContextPlanner | None = None,
        async_context: AsyncContextPlanner | None = None,
        tool_result_view_policy: ToolResultViewPolicy | None = None,
        model_tool_view: ModelToolView | None = None,
        compaction: CompactionRuntimeConfig | None = None,
        summary_provider: ModelProvider | None = None,
        approval_responder: ApprovalResponder | None = None,
        step_notices: ToolStepNoticeSource | None = None,
        session_baseline: WorkspaceChangeObserver | None = None,
    ) -> None:
        """创建Kernel宿主：校验构造参数，登记全部工具，建立共用依赖与各协作者；不读写Session。

        校验与装配由`assemble_runtime`完成，步骤见该函数。任一步不合法时抛出`KernelError`，对象
        不可使用；构造不打开Session，也不启动任何Task。

        Args:
            store: Session端口；`__aenter__`时取得其Runtime宿主身份并初始化。
            provider: 主模型Provider。
            tools: 旧工具入口（不带执行范围）；None表示不使用旧入口。与`scoped_tools`互斥；两者都
                为None时使用`NoTools`（没有宿主工具）。
            options: 行为选项：开关与调节值（提问、计划、并行上限、参数还原、完成守卫、未知用量
                策略、截断恢复、宿主说明落历史、上限说明、压缩窗口），字段含义与取值要求见
                `RuntimeOptions`；None表示全部取默认值。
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
            observability: Trace与指标出口；None时使用`NoOpObservability`（不导出）。
            fault: 故障注入回调，参数是注入点名（例如`runtime.before_approval_decision`）；测试
                用它在指定位置抛出异常或终止进程。None时为不做任何事的函数。
            context: 同步Context Planner；与`async_context`互斥；两者都为None时不准备Context。
            async_context: 异步Context Planner；与`context`互斥。
            tool_result_view_policy: 工具结果在模型历史中的视图策略；None时使用默认策略。
                保存的是深拷贝，调用方之后修改原对象不影响本Runtime。
            model_tool_view: 宿主工具视图，按当前Turn选出本步向模型展示的工具；None表示展示
                全部可广告工具。
            compaction: 自动压缩配置，保存深拷贝；None表示不自动压缩。必须与
                `summary_provider`同时提供或同时省略。
            summary_provider: 生成压缩摘要使用的Provider。
            approval_responder: 宿主应答器，对Trusted Action审批请求当场给出系统决定，返回None
                表示交给人工（ADR 0113）；参数为None表示全部审批交给人工。
            step_notices: 工具步骤说明的来源；None表示不补发工具步骤说明。
            session_baseline: 会话基线的Workspace观察端口；提供即启用会话基线（ADR 0131）。

        Raises:
            KernelError: `tool_concurrency_invalid`（并行上限不是 1 到 16 的整数）、
                `question_runtime_invalid`（`options.questions_enabled`不是`bool`）、
                `tool_runtime_conflict`、`context_runtime_conflict`、
                `compaction_runtime_incomplete`、`invalid_runtime_configuration`（布尔开关或完成
                守卫取值不合法）、`artifact_store_mismatch`、`duplicate_tool`，以及工具契约或
                Trusted Action配置不合法时由对应模块抛出的错误。
        """
        ports = RuntimePorts(
            store=store,
            provider=provider,
            tools=tools,
            scoped_tools=scoped_tools,
            trusted_actions=trusted_actions,
            artifacts=artifacts,
            public_output_protection=public_output_protection,
            artifact_verifier=artifact_verifier,
            artifact_access=artifact_access,
            on_delta=on_delta,
            observability=observability,
            fault=fault,
            context=context,
            async_context=async_context,
            tool_result_view_policy=tool_result_view_policy,
            model_tool_view=model_tool_view,
            compaction=compaction,
            summary_provider=summary_provider,
            approval_responder=approval_responder,
            step_notices=step_notices,
            session_baseline=session_baseline,
        )
        # 本Runtime的全部协作者；每个公共方法委托给其中一个，此后不再替换。
        self._collaborators = assemble_runtime(ports, options)
        self.store = store
        self.provider = provider
        self.tools = self._collaborators.tools

    async def __aenter__(self) -> Self:
        """打开Runtime：取得Session的Runtime宿主身份，初始化Session，恢复上次进程留下的活跃Turn。

        由`RuntimeLifetime.open`实现；步骤与每一步失败时的去向见该方法。

        Returns:
            本对象。

        Raises:
            KernelError: `runtime_open`、`runtime_busy`，Session初始化或校验失败，或恢复某个
                Turn失败（错误码见`TurnRecovery._recover_open_turn`）。
        """
        await self._collaborators.lifetime.open()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """关闭Runtime：拒绝新的调用，在独立Task中完成关闭（`RuntimeLifetime._close_runtime`），并保证它做完。

        由`RuntimeLifetime.close`实现；步骤与每一步失败时的去向见该方法。

        Args:
            exc_type: `async with`块内抛出的异常类型；正常退出时为None。
            exc: `async with`块内抛出的异常；正常退出时为None。
            traceback: 该异常的回溯；正常退出时为None。三者原样转交宿主身份上下文的退出。

        Raises:
            asyncio.CancelledError: 调用本方法的Task在关闭期间被取消；关闭已经完成。
        """
        await self._collaborators.lifetime.close(exc_type, exc, traceback)

    def subscribe_deltas(self, listener: Callable[[ItemDelta], None]) -> Callable[[], None]:
        """订阅live-only文本增量；持久恢复仍以ItemFinished和Replay为准。

        由`RuntimeState.subscribe_deltas`实现；步骤与每一步失败时的去向见该方法。

        Args:
            listener: 接收每条`ItemDelta`的回调；同一个回调重复订阅只登记一次。

        Returns:
            取消订阅的函数；可以重复调用，回调已经移除时什么也不做。
        """
        return self._collaborators.state.subscribe_deltas(listener)

    async def validate_public_input(self, value: JsonValue) -> None:
        """协议和直接调用共用入站保护；独立父取消，不借用其他活跃Turn的Token。

        由`PublicBoundary.validate_input`实现；步骤与每一步失败时的去向见该方法。

        Args:
            value: 用户可控的输入，已解析为JSON值（例如`{"answer": ...}`或整条协议消息）。

        Raises:
            KernelError: `runtime_closed`；检查未通过或没有做完时为输入侧错误码
                （`INPUT_FAILURE_CODES`的值之一，例如`public_input_secret_leak`）。
        """
        await self._collaborators.boundary.validate_input(value)

    async def validate_public_output(self, value: JsonValue) -> None:
        """新Receipt或Fork投影的完整检查，不据此授权未登记版本的历史正文。

        由`PublicBoundary.validate_output`实现；步骤与每一步失败时的去向见该方法。

        Args:
            value: 即将公开的完整JSON值。

        Raises:
            KernelError: `runtime_closed`；检查未通过或没有做完时为输出侧错误码
                （`public_output_secret_leak`、`public_output_secret_unavailable`、
                `public_output_limit`、`public_output_timeout`、`public_output_protection_failed`）。
        """
        await self._collaborators.boundary.validate_output(value)

    async def validate_public_frame(self, body: bytes) -> None:
        """检查编码后的完整协议JSONL原字节；不根据预览或部分字段授权响应。

        由`PublicBoundary.validate_frame`实现；步骤与每一步失败时的去向见该方法。

        Args:
            body: 编码完成、即将写出的完整JSONL字节。

        Raises:
            KernelError: `runtime_closed`；检查未通过或没有做完时为输出侧错误码。
        """
        await self._collaborators.boundary.validate_frame(body)

    async def create_thread(self, workspace: str, *, thread_id: UUID | None = None) -> Thread:
        """创建一个绑定`workspace`的新Thread；指定的`thread_id`已存在且Workspace相同时原样返回。

        由`ThreadLifecycle.create`实现；步骤与每一步失败时的去向见该方法。

        Args:
            workspace: Thread绑定的Workspace，由调用方给出，原样持久化。
            thread_id: 调用方指定的Thread ID，用于幂等创建；None时生成新ID。

        Returns:
            新创建的Thread，或已存在的同一Thread。

        Raises:
            KernelError: `runtime_closed`、入站保护拒绝、`thread_create_conflict`，或Session读取、
                追加失败。
        """
        return await self._collaborators.threads.create(workspace, thread_id=thread_id)

    async def resume_thread(self, thread_id: UUID) -> Thread:
        """重新附着到已持久化Thread；恢复动作只发生在Runtime打开阶段。

        由`ThreadLifecycle.resume`实现；步骤与每一步失败时的去向见该方法。

        Args:
            thread_id: 要附着的Thread。

        Returns:
            Thread当前投影的深拷贝。

        Raises:
            KernelError: `runtime_closed`、`thread_not_found`、`thread_archived`（已归档的
                Thread不能恢复），或Session读取失败。
        """
        return await self._collaborators.threads.resume(thread_id)

    async def fork_thread(
        self,
        source_thread_id: UUID,
        *,
        request_id: str,
        through_turn_id: UUID | None = None,
    ) -> Thread:
        """在终结Turn边界冻结只读模型历史，并以来源CAS创建独立Thread。

        由`ThreadForker.fork`实现；步骤与每一步失败时的去向见该方法。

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
        return await self._collaborators.forker.fork(
            source_thread_id, request_id=request_id, through_turn_id=through_turn_id
        )

    async def archive_thread(self, thread_id: UUID, *, reason: str | None = None) -> Thread:
        """将无活跃Turn的Thread原子标记为只读归档；重复请求返回已有状态。

        由`ThreadLifecycle.archive`实现；步骤与每一步失败时的去向见该方法。

        Args:
            thread_id: 要归档的Thread。
            reason: 归档原因，原样持久化；None表示不记录原因。重复归档时必须与第一次相同。

        Returns:
            归档后的Thread；重复请求时为已有状态的深拷贝。

        Raises:
            KernelError: `runtime_closed`、入站保护拒绝、`thread_not_found`、
                `thread_archive_conflict`、`thread_busy`，或追加失败。
        """
        return await self._collaborators.threads.archive(thread_id, reason=reason)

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

        由`TurnRunner.run_turn`实现；步骤与每一步失败时的去向见该方法。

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
            KernelError: `runtime_closed`、入站保护拒绝、接纳失败（见`TurnAdmission.accept`）、
                终结Turn本身失败，或宿主应答器的决定提交失败。Turn循环中的错误已由
                `BoundedTurnRun.run`落为`failed`终态，不再抛出。
            asyncio.CancelledError: 调用本方法的Task被取消。
        """
        return await self._collaborators.runner.run_turn(
            thread_id, prompt, request_id=request_id, budget=budget, trace_context=trace_context
        )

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

        由`TurnAdmission.accept_turn`实现；步骤与每一步失败时的去向见该方法。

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
            KernelError: `runtime_closed`，或接纳失败（见`TurnAdmission.accept`）。
        """
        return await self._collaborators.admission.accept_turn(
            thread_id, prompt, request_id=request_id, budget=budget, trace_context=trace_context
        )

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

        由`TurnRetrier.retry_turn`实现；步骤与每一步失败时的去向见该方法。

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
        return await self._collaborators.retrier.retry_turn(
            thread_id,
            source_turn_id,
            request_id=request_id,
            budget=budget,
            trace_context=trace_context,
        )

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

        由`TurnAdmission.accept_retry_turn`实现；步骤与每一步失败时的去向见该方法。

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
                `turn_not_retryable`、`retry_unsafe_effect`，或其他接纳失败（见`TurnAdmission.accept`）。
        """
        return await self._collaborators.admission.accept_retry_turn(
            thread_id,
            source_turn_id,
            request_id=request_id,
            budget=budget,
            trace_context=trace_context,
        )

    async def resume_turn(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """显式续跑一个停在持久边界的Turn，直到它终结或再次停在等待边界。

        由`TurnResumer.resume_turn`实现；步骤与每一步失败时的去向见该方法。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要续跑的Turn。

        Returns:
            终结的Turn，或停在`waiting_input`、`waiting_approval`的Turn；Turn已经终结时原样返回。

        Raises:
            KernelError: 见`TurnResumer._resume_turn`。
            asyncio.CancelledError: 调用本方法的Task被取消。
        """
        return await self._collaborators.resumer.resume_turn(thread_id, turn_id)

    async def cancel(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """用户取消一个Turn：先持久化取消意图，再通知正在执行它的Task，或直接终结暂停的Turn。

        由`TurnCanceller.cancel`实现；步骤与每一步失败时的去向见该方法。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要取消的Turn。

        Returns:
            正在本Runtime执行的Turn返回`cancelling`状态（终态由执行方随后提交）；暂停的Turn
            返回`cancelled`；已经终结的Turn原样返回。

        Raises:
            KernelError: `runtime_closed`、`turn_not_found`，或提交失败。
        """
        return await self._collaborators.canceller.cancel(thread_id, turn_id)

    async def steer_turn(
        self,
        thread_id: UUID,
        turn_id: UUID,
        text: str,
        *,
        request_id: str,
    ) -> Turn:
        """把用户补充输入原子追加到当前Turn；不创建新Turn或取消当前Provider。

        由`TurnInputs.steer_turn`实现；步骤与每一步失败时的去向见该方法。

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
        return await self._collaborators.inputs.steer_turn(
            thread_id, turn_id, text, request_id=request_id
        )

    async def reply_question(
        self,
        thread_id: UUID,
        turn_id: UUID,
        question_id: UUID,
        *,
        answer: str,
    ) -> Turn:
        """把Question、Answer和ask_user Tool Result按同一Session事务结算。

        由`TurnInputs.reply_question`实现；步骤与每一步失败时的去向见该方法。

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
        return await self._collaborators.inputs.reply_question(
            thread_id, turn_id, question_id, answer=answer
        )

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

        由`ApprovalReplies.reply_approval`实现；步骤与每一步失败时的去向见该方法。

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
                `ApprovalReplies._reply_approval`列出的错误码。
        """
        return await self._collaborators.replies.reply_approval(
            thread_id, turn_id, approval_id, fingerprint=fingerprint, decision=decision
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
