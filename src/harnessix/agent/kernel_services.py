"""内核协作者共用的显式依赖：行为选项（`RuntimeOptions`），以及端口与提交方法（`KernelServices`）。

`AgentRuntime`把职责分给多个协作者：压缩（`CompactionCoordinator`）、请求组装
（`ModelRequestBuilder`）、模型采样（`ModelSampler`、`ModelStepCloser`）、工具执行
（`ToolCallExecutor`）、Turn终结（`TurnFinisher`）与宿主说明（`HostNoticePublisher`）。它们需要
同一批端口（Session、Provider、工具入口、Trusted Action协调器、Artifact发布与核对、公开输出保护、
Context Planner），以及同一套提交事实的方法。这些依赖集中在本模块、按公开名字提供，协作者之间
因此不必互相读取对方或`AgentRuntime`的私有成员。

本模块不负责：校验构造参数（`AgentRuntime.__init__`与`runtime_configuration`模块）、Turn的调度与
状态机，也不保存任何随Turn变化的调度状态；那些状态各自归唯一使用它的协作者所有。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from harnessix.agent.completion_guard import CompletionGuardMode
from harnessix.agent.ports import ScopedToolRuntime, ToolRuntime, ToolStepNoticeSource
from harnessix.agent.session_baseline import WorkspaceChangeObserver
from harnessix.agent.telemetry import KernelTelemetry
from harnessix.agent.tool_catalog import ToolCatalog
from harnessix.agent.trusted_action_runtime import TrustedActionSessionRuntime
from harnessix.agent.turn_budget_compaction import STOP_ON_UNKNOWN_USAGE, UnknownUsagePolicy
from harnessix.artifacts.ports import (
    ArtifactAccessScope,
    ArtifactPublisher,
    ArtifactReferenceVerifier,
)
from harnessix.context.compaction_runtime_contracts import (
    CompactionRuntimeConfig,
    CompactionTokenWindow,
)
from harnessix.context.ports import AsyncContextPlanner, ContextPlanner
from harnessix.context.tool_result_contracts import ToolResultViewPolicy
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.publication import PublicOutputProtection, protect_json
from harnessix.models.contracts import ModelProvider
from harnessix.session.ports import SessionStore
from harnessix.thread.models import (
    EventDraft,
    EventPayload,
    ItemDelta,
    Thread,
    TurnStateChanged,
    TurnStatus,
)

# 取得某个Thread的Runtime锁；同一Thread总是返回同一把锁，由`AgentRuntime`登记和持有。
type ThreadLockFactory = Callable[[UUID], asyncio.Lock]


@dataclass(frozen=True, slots=True, kw_only=True)
class RuntimeOptions:
    """`AgentRuntime`构造时确定、此后不变的行为选项；每个字段对应构造函数的一个同义参数。

    值已经过`AgentRuntime.__init__`校验，这里不再校验。默认值与构造函数的默认值相同：
    不传任何选项时内核保持最保守的行为。
    """

    # 是否注册内置的`ask_user`工具并接受提问回答；默认关闭，关闭时`reply_question`一律拒绝。
    questions_enabled: bool = False
    # 是否注册内置的`update_plan`工具并由内核原子发布计划；默认关闭。
    planning_enabled: bool = False
    # 一步内并行执行的只读工具调用上限（1到16）；默认4。
    max_parallel_tools: int = 4
    # 是否按工具Schema还原被字符串化的数组/对象参数；默认保持Provider给出的原样参数。
    normalize_stringified_arguments: bool = False
    # 完成守卫模式：不像完成的纯文本回复改为补发继续提示；默认"off"，照常完成。
    completion_guard: CompletionGuardMode = "off"
    # 已有尝试未完整报回用量时是否按预留额继续发起请求；默认停止，避免在费用不明时继续花钱。
    unknown_usage: UnknownUsagePolicy = STOP_ON_UNKNOWN_USAGE
    # 是否在回复被输出上限截断等可恢复情况下补发提示继续；默认关闭，按原错误失败。
    recover_truncated_replies: bool = False
    # 预算与目录的宿主说明是否落为历史Item（请求只追加，ADR 0132）；默认关闭，逐请求附加。
    history_notes: bool = False
    # 是否在Turn开头向模型说明时限与调用上限（ADR 0180，无人值守运行开启）；默认关闭。
    limits_notice: bool = False
    # 模型窗口的Token声明；提供时压缩触发点与Context输入上限按真实输入Token校准，默认None不校准。
    compaction_window: CompactionTokenWindow | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class KernelServices:
    """一个`AgentRuntime`实例里所有协作者共用的端口、长期助手和提交方法。

    生命周期：`AgentRuntime.__init__`完成全部校验后创建一次，随Runtime存续；字段此后不再替换。
    所有权：端口对象由宿主注入并由宿主关闭；本对象只引用它们。Thread锁表、活跃Turn表和增量
    订阅者归`AgentRuntime`所有，这里只持有访问它们的三个回调（`thread_lock`、`active_token`、
    `emit_delta`）。本对象不保存任何随Turn变化的调度状态。
    并发：字段只读，可在任意Task中使用。提交方法在内部取对应Thread的锁，调用方不得已持有
    该锁（锁不可重入）。
    """

    # Session端口：全部持久事实只经它读写。
    store: SessionStore
    # 主模型Provider：Turn的每个模型步骤都经它采样。
    provider: ModelProvider
    # 压缩摘要使用的Provider；未配置自动压缩时为None。
    summary_provider: ModelProvider | None
    # 内核的Trace与指标出口。
    telemetry: KernelTelemetry
    # 故障注入点：测试在指定位置抛出异常或终止进程；生产环境是空函数。点名是恢复测试的合同。
    fault: Callable[[str], None]
    # 取得Thread锁（见`ThreadLockFactory`）。
    thread_lock: ThreadLockFactory
    # 正在本Runtime执行的Turn的取消令牌；Turn不在执行中时返回None。
    active_token: Callable[[UUID], CancelToken | None]
    # 把live-only的文本增量交给宿主回调与订阅者；不持久化。
    emit_delta: Callable[[ItemDelta], None]
    # 旧工具入口（不带执行范围）；宿主没有传入旧工具入口时是`NoTools`（没有任何工具）。
    legacy_tools: ToolRuntime
    # 带执行范围的工具入口；与旧入口互斥，未配置时为None。
    scoped_tools: ScopedToolRuntime | None
    # 已注册工具契约目录与模型可见工具的选择。
    catalog: ToolCatalog
    # Trusted Action的跨账本协调器；产品组合未提供Gateway时为None。
    trusted_actions: TrustedActionSessionRuntime | None
    # Artifact发布器；未配置时工具不得返回Artifact载荷。
    artifacts: ArtifactPublisher | None
    # 模型历史中Artifact引用的验证器（选择规则见`select_artifact_verifier`）；None时历史一旦出现
    # 引用，准备模型历史即以`context_artifact_verifier_required`失败。
    artifact_verifier: ArtifactReferenceVerifier | None
    # 当前Workspace对Artifact的访问能力（来源见`resolve_artifact_access`）；None时历史一旦出现引用，
    # 准备模型历史即以`context_artifact_scope_required`失败。
    artifact_access: ArtifactAccessScope | None
    # 公开输出保护（Secret扫描）；None表示宿主未启用。
    public_output_protection: PublicOutputProtection | None
    # 同步Context规划器；与`async_context`互斥。两者都为None时不做Context规划，也不提交检查记录。
    context: ContextPlanner | None
    # 异步Context规划器，随取消令牌中止；与`context`互斥，两者都配置时构造即失败。
    async_context: AsyncContextPlanner | None
    # 工具结果在模型历史中的视图策略（构造时的深拷贝）。
    tool_result_view_policy: ToolResultViewPolicy
    # 工具步骤说明的来源；None表示不补发。
    step_notices: ToolStepNoticeSource | None
    # 会话基线的工作区观察端口；提供即启用会话基线。
    session_baseline: WorkspaceChangeObserver | None
    # 自动压缩配置（构造时的深拷贝）；None表示不压缩。
    compaction: CompactionRuntimeConfig | None
    # 构造时确定的行为选项（见`RuntimeOptions`）。
    options: RuntimeOptions

    async def commit(
        self, thread_id: UUID, turn_id: UUID, payloads: Sequence[EventPayload]
    ) -> Thread:
        """先做公开输出检查，再在Thread锁内以CAS追加一批事实；原事件与正文不做替换。

        前置条件：调用方未持有该Thread的锁。
        失败语义：检查未通过或CAS冲突时不写入任何事件，异常原样抛出；Session拒绝的事实
        （`invalid_event`）同样不留下部分写入。

        Args:
            thread_id: 目标Thread。
            turn_id: 事实所属的Turn。
            payloads: 按顺序追加的事件载荷，同一事务提交。

        Returns:
            追加后的Thread投影。

        Raises:
            KernelError: 公开保护拒绝、序号冲突或事件不符合账本契约。
            TurnCancelled: 检查期间该Turn被取消。
        """
        await self.protect_payloads(turn_id, payloads)
        return await self.append_payloads(thread_id, turn_id, payloads)

    async def protect_payloads(self, turn_id: UUID, payloads: Sequence[EventPayload]) -> None:
        """对将要公开的事件载荷做公开输出检查；未配置保护时不做任何事。

        检查随该Turn的取消令牌中止；Turn不在执行中（例如恢复路径）时使用一个不会取消的令牌。
        本方法不取Thread锁，也不写入Session。

        Args:
            turn_id: 载荷所属的Turn，用来找到它的取消令牌。
            payloads: 要检查的事件载荷，按JSON形式整体检查。

        Raises:
            KernelError: 载荷含受保护内容，或保护能力不可用。
            TurnCancelled: 检查期间该Turn被取消。
        """
        if self.public_output_protection is not None:
            active = self.active_token(turn_id)
            await protect_json(
                self.public_output_protection,
                [payload.model_dump(mode="json") for payload in payloads],
                active if active is not None else CancelToken(),
            )

    async def append_payloads(
        self, thread_id: UUID, turn_id: UUID, payloads: Sequence[EventPayload]
    ) -> Thread:
        """把已通过公开检查的事实在Thread锁内以CAS追加；期望序号取自投影行（ADR 0168 D4）。

        前置条件：`payloads`已经过`protect_payloads`；调用方未持有该Thread的锁。
        失败语义：序号冲突或Session拒绝时不写入，异常原样抛出。

        Args:
            thread_id: 目标Thread。
            turn_id: 事实所属的Turn，写入每条`EventDraft`。
            payloads: 按顺序追加的事件载荷，同一事务提交。

        Returns:
            追加后的Thread投影。
        """
        # 持锁：读取期望序号与追加之间不能插入本Runtime的其他写入。
        async with self.thread_lock(thread_id):
            expected = await self.store.committed_sequence(thread_id)
            return await self.store.append(
                thread_id,
                [EventDraft(turn_id=turn_id, payload=p) for p in payloads],
                expected_sequence=expected,
            )

    async def transition_turn(
        self,
        thread_id: UUID,
        turn_id: UUID,
        status: TurnStatus,
        *,
        reason: Literal["normal", "context_overflow", "steering"] = "normal",
    ) -> Thread:
        """提交一次Turn状态迁移（`TurnStateChanged`）；迁移是否合法由Reducer判定。

        提交走`commit`：先做公开输出检查，再在Thread锁内以CAS追加。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 迁移状态的Turn。
            status: 目标状态。
            reason: 迁移原因，写入事件，供回放与界面区分普通迁移、Context Overflow重入与
                Steering重入。

        Returns:
            迁移后的Thread投影。

        Raises:
            KernelError: Reducer判定迁移不合法，或提交失败（见`commit`）。
        """
        return await self.commit(
            thread_id,
            turn_id,
            [TurnStateChanged(status=status, reason=reason)],
        )
